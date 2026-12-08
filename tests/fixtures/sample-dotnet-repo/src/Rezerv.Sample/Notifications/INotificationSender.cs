namespace Rezerv.Sample.Notifications;

public interface INotificationSender
{
    void Send(Guid guestId, string subject, string body);
}
