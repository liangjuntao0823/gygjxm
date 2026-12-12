using System.Text;
using GongyuPcUploader.Models;

namespace GongyuPcUploader.Services;

public static class MediaNaming
{
    public static string NewId() => Guid.NewGuid().ToString("N")[..8].ToLowerInvariant();

    public static string ImageName(string roomKey, string id, int sequence = 1) =>
        $"{roomKey}-JPG-{id}-{sequence}.jpg";

    public static string VideoName(string roomKey, string extension, string id, int sequence = 1)
    {
        var ext = CleanExtension(extension, "mov");
        return $"{roomKey}-{ext.ToUpperInvariant()}-{id}-{sequence}.{ext}";
    }

    public static string CloudVideoName(string mediaName)
    {
        var withoutExt = Path.GetFileNameWithoutExtension(mediaName);
        return withoutExt + ".mp4";
    }

    public static string CloudKey(string roomKey, string mediaName) => $"houses/{roomKey}/{mediaName}";

    public static string CloudVideoKey(string roomKey, string mediaName) =>
        $"houses/{roomKey}/{CloudVideoName(mediaName)}";

    public static string VideoThumbKey(string ownerUsername, string roomKey, string mediaName) =>
        $"users/{ownerUsername}/shares/{roomKey}/{mediaName}.vthumb.jpg";

    public static string CleanExtension(string? extension, string fallback)
    {
        var ext = (extension ?? "").Trim().TrimStart('.').ToLowerInvariant();
        if (ext.Length == 0) return fallback;
        var sb = new StringBuilder(ext.Length);
        foreach (var ch in ext)
        {
            if (char.IsAsciiLetterOrDigit(ch)) sb.Append(ch);
        }
        return sb.Length == 0 ? fallback : sb.ToString();
    }

    public static bool IsVideoExtension(string extension)
    {
        var ext = CleanExtension(extension, "");
        return ext is "mp4" or "mov" or "m4v" or "3gp" or "3g2" or "avi" or "mkv" or "webm" or "mpg" or "mpeg" or "ts";
    }

    public static string MimeTypeForMedia(MediaKind kind, string mediaName)
    {
        if (kind == MediaKind.Video) return "video/mp4";
        var ext = CleanExtension(Path.GetExtension(mediaName), "jpg");
        return ext switch
        {
            "png" => "image/png",
            "webp" => "image/webp",
            "gif" => "image/gif",
            "heic" or "heif" => "image/heic",
            _ => "image/jpeg"
        };
    }
}
