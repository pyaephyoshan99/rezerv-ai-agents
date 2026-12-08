using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

namespace RoslynIndexer;

/// <summary>
/// Usage: RoslynIndexer --root &lt;repo&gt; --out &lt;index.json&gt;
///
/// Parses every .cs file under the root (build output, .git and symlinks skipped) into one compilation, with the
/// .NET runtime's assemblies as references and the SDK's implicit usings. Writes the declared types and members
/// (signature, file, lines, first summary line) and where each is referenced in the repository. References into
/// external packages are not resolved: only code in the repository is indexed.
/// </summary>
public static class Program
{
    public const int FormatVersion = 1;
    private const int MaxFiles = 20_000;
    private const long MaxFileBytes = 1_000_000;
    private const int MaxReferencesPerSymbol = 200;

    private static readonly HashSet<string> SkipDirs = new(StringComparer.OrdinalIgnoreCase)
    {
        ".git", "bin", "obj", "node_modules", "TestResults", ".vs", ".idea", "packages",
    };

    private const string ImplicitUsings = """
        global using System;
        global using System.Collections.Generic;
        global using System.IO;
        global using System.Linq;
        global using System.Net.Http;
        global using System.Threading;
        global using System.Threading.Tasks;
        """;

    public static int Main(string[] args)
    {
        string? root = null;
        string? output = null;
        for (var i = 0; i < args.Length - 1; i += 2)
        {
            switch (args[i])
            {
                case "--root":
                    root = args[i + 1];
                    break;
                case "--out":
                    output = args[i + 1];
                    break;
                default:
                    return Fail($"unknown option {args[i]}");
            }
        }

        if (root is null || output is null || args.Length % 2 != 0)
        {
            return Fail("usage: RoslynIndexer --root <repo> --out <index.json>");
        }

        if (!Directory.Exists(root))
        {
            return Fail($"not a directory: {root}");
        }

        var index = Build(Path.GetFullPath(root));
        var options = new JsonSerializerOptions
        {
            PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
            DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
        };
        File.WriteAllText(output, JsonSerializer.Serialize(index, options));
        Console.WriteLine($"indexed {index.Files.Count} files, {index.Symbols.Count} symbols");
        return 0;
    }

    private static int Fail(string message)
    {
        Console.Error.WriteLine(message);
        return 2;
    }

    public static SymbolIndex Build(string root)
    {
        var files = SourceFiles(root);
        var parse = new CSharpParseOptions(LanguageVersion.Latest);
        var trees = new List<SyntaxTree>();
        var fileEntries = new List<FileEntry>();
        foreach (var file in files)
        {
            var bytes = File.ReadAllBytes(file);
            var rel = Path.GetRelativePath(root, file).Replace('\\', '/');
            var text = Encoding.UTF8.GetString(bytes);
            trees.Add(CSharpSyntaxTree.ParseText(text, parse, path: rel));
            fileEntries.Add(new FileEntry(rel, Convert.ToHexString(SHA256.HashData(bytes)).ToLowerInvariant()));
        }

        trees.Add(CSharpSyntaxTree.ParseText(ImplicitUsings, parse, path: "<implicit-usings>"));
        var compilation = CSharpCompilation.Create(
            "Index",
            trees,
            RuntimeReferences(),
            new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary, nullableContextOptions: NullableContextOptions.Enable));

        var symbols = new Dictionary<string, SymbolEntry>(StringComparer.Ordinal);
        var models = new Dictionary<SyntaxTree, SemanticModel>();
        foreach (var tree in trees)
        {
            if (tree.FilePath == "<implicit-usings>")
            {
                continue;
            }

            var model = compilation.GetSemanticModel(tree);
            models[tree] = model;
            foreach (var node in tree.GetRoot().DescendantNodes())
            {
                if (!IsDeclaration(node))
                {
                    continue;
                }

                var symbol = model.GetDeclaredSymbol(node);
                if (symbol is null || symbol.IsImplicitlyDeclared)
                {
                    continue;
                }

                var id = symbol.GetDocumentationCommentId();
                if (id is null || symbols.ContainsKey(id))
                {
                    continue; // partial types: the first declaration wins
                }

                var span = tree.GetLineSpan(node.Span);
                symbols[id] = new SymbolEntry
                {
                    Id = id,
                    Name = symbol.Name == ".ctor" ? symbol.ContainingType.Name : symbol.Name,
                    QualifiedName = Qualified(symbol),
                    Kind = KindOf(symbol),
                    Signature = symbol.ToDisplayString(SymbolDisplayFormat.CSharpShortErrorMessageFormat),
                    Container = symbol.ContainingType?.ToDisplayString() ?? symbol.ContainingNamespace?.ToDisplayString(),
                    Path = tree.FilePath,
                    Line = span.StartLinePosition.Line + 1,
                    EndLine = span.EndLinePosition.Line + 1,
                    Summary = Summary(symbol),
                };
            }
        }

        foreach (var (tree, model) in models)
        {
            foreach (var node in tree.GetRoot().DescendantNodes())
            {
                ISymbol? target = node switch
                {
                    BaseObjectCreationExpressionSyntax creation => model.GetSymbolInfo(creation).Symbol,
                    SimpleNameSyntax name when !IsCreatedTypeName(name) => model.GetSymbolInfo(name).Symbol,
                    _ => null,
                };
                var id = target?.OriginalDefinition.GetDocumentationCommentId();
                if (id is null || !symbols.TryGetValue(id, out var entry) || entry.References.Count >= MaxReferencesPerSymbol)
                {
                    continue;
                }

                var line = tree.GetLineSpan(node.Span).StartLinePosition.Line + 1;
                var reference = new ReferenceEntry(tree.FilePath, line);
                if (!(entry.Path == reference.Path && line >= entry.Line && line <= entry.EndLine && entry.Kind != "type")
                    && !entry.References.Contains(reference))
                {
                    entry.References.Add(reference);
                }
            }
        }

        return new SymbolIndex(
            FormatVersion,
            fileEntries.OrderBy(f => f.Path, StringComparer.Ordinal).ToList(),
            symbols.Values.OrderBy(s => s.Path, StringComparer.Ordinal).ThenBy(s => s.Line).ToList());
    }

    private static List<string> SourceFiles(string root)
    {
        var found = new List<string>();
        var pending = new Stack<string>();
        pending.Push(root);
        while (pending.Count > 0 && found.Count < MaxFiles)
        {
            var dir = pending.Pop();
            foreach (var sub in Directory.EnumerateDirectories(dir).OrderBy(d => d, StringComparer.Ordinal))
            {
                var info = new DirectoryInfo(sub);
                if (!SkipDirs.Contains(info.Name) && info.LinkTarget is null)
                {
                    pending.Push(sub);
                }
            }

            foreach (var file in Directory.EnumerateFiles(dir, "*.cs").OrderBy(f => f, StringComparer.Ordinal))
            {
                var info = new FileInfo(file);
                if (info.LinkTarget is null && info.Length <= MaxFileBytes && found.Count < MaxFiles)
                {
                    found.Add(file);
                }
            }
        }

        found.Sort(StringComparer.Ordinal);
        return found;
    }

    private static IEnumerable<MetadataReference> RuntimeReferences()
    {
        var tpa = AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES") as string ?? string.Empty;
        return tpa.Split(Path.PathSeparator, StringSplitOptions.RemoveEmptyEntries)
            .Where(p => Path.GetFileName(p).StartsWith("System", StringComparison.Ordinal)
                || Path.GetFileName(p) is "mscorlib.dll" or "netstandard.dll")
            .Select(p => MetadataReference.CreateFromFile(p));
    }

    private static bool IsDeclaration(SyntaxNode node) => node is BaseTypeDeclarationSyntax
        or DelegateDeclarationSyntax
        or MethodDeclarationSyntax
        or ConstructorDeclarationSyntax
        or PropertyDeclarationSyntax
        or EventDeclarationSyntax
        or EnumMemberDeclarationSyntax;

    private static bool IsCreatedTypeName(SimpleNameSyntax name) =>
        name.Parent is ObjectCreationExpressionSyntax creation && creation.Type == name;

    private static string KindOf(ISymbol symbol) => symbol switch
    {
        INamedTypeSymbol { TypeKind: TypeKind.Interface } => "interface",
        INamedTypeSymbol { TypeKind: TypeKind.Enum } => "enum",
        INamedTypeSymbol { IsRecord: true } => "record",
        INamedTypeSymbol { TypeKind: TypeKind.Struct } => "struct",
        INamedTypeSymbol { TypeKind: TypeKind.Delegate } => "delegate",
        INamedTypeSymbol => "class",
        IMethodSymbol { MethodKind: MethodKind.Constructor } => "constructor",
        IMethodSymbol => "method",
        IPropertySymbol => "property",
        IEventSymbol => "event",
        IFieldSymbol => "enum_member",
        _ => "other",
    };

    private static string Qualified(ISymbol symbol)
    {
        var name = symbol.Name == ".ctor" ? symbol.ContainingType.Name : symbol.Name;
        return symbol.ContainingType is null ? name : $"{Qualified(symbol.ContainingType)}.{name}";
    }

    private static string? Summary(ISymbol symbol)
    {
        var xml = symbol.GetDocumentationCommentXml();
        if (string.IsNullOrWhiteSpace(xml))
        {
            return null;
        }

        var start = xml.IndexOf("<summary>", StringComparison.Ordinal);
        var end = xml.IndexOf("</summary>", StringComparison.Ordinal);
        if (start < 0 || end <= start)
        {
            return null;
        }

        var text = string.Join(' ', xml[(start + 9)..end].Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries));
        return text.Length > 300 ? text[..300] : text;
    }
}

public sealed record SymbolIndex(int Version, List<FileEntry> Files, List<SymbolEntry> Symbols);

public sealed record FileEntry(string Path, string Sha256);

public sealed record ReferenceEntry(string Path, int Line);

public sealed class SymbolEntry
{
    public required string Id { get; init; }

    public required string Name { get; init; }

    public required string QualifiedName { get; init; }

    public required string Kind { get; init; }

    public required string Signature { get; init; }

    public string? Container { get; init; }

    public required string Path { get; init; }

    public required int Line { get; init; }

    public required int EndLine { get; init; }

    public string? Summary { get; init; }

    public List<ReferenceEntry> References { get; } = new();
}
