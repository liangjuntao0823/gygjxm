namespace GongyuPcUploader.Models;

public enum MediaKind
{
    Image,
    Video
}

public sealed class MediaSource
{
    public string SourcePath { get; set; } = "";
    public string FileName { get; set; } = "";
    public MediaKind Kind { get; set; }
    public long Size { get; set; }
}

public sealed class UploadRequest
{
    public string RoomInput { get; set; } = "";
    public string Landlord { get; set; } = "";
    public string Layout { get; set; } = "";
    public string PriceText { get; set; } = "";
    public string Password { get; set; } = "";
    public string Remark { get; set; } = "";
    public string Status { get; set; } = "available";
    public bool Compress { get; set; } = true;
    public List<MediaSource> Media { get; set; } = new();
    // v1.2.2：重复房源更新媒体。ReplaceExisting 为真时跳过「房号已存在」拦截，
    // 把新媒体并入已有账本（而不是整条覆盖），并可删除指定的旧媒体。
    public bool ReplaceExisting { get; set; }
    public List<string> RemoveMediaNames { get; set; } = new();
}

public sealed class UploadProgress
{
    public double Percent { get; init; }
    public string Stage { get; init; } = "";
    public string Detail { get; init; } = "";
}

public sealed class PreparedMedia
{
    public MediaSource Source { get; init; } = new();
    public string MediaName { get; set; } = "";
    /// <summary>服务器落盘名：视频由 .mov 等统一为同名 .mp4，图片保持原名。</summary>
    public string UploadName { get; set; } = "";
    public string StagedPath { get; set; } = "";
    public string CloudKey { get; set; } = "";
    public string ContentType { get; set; } = "application/octet-stream";
    public long Size { get; set; }
    public string? ThumbnailPath { get; set; }
    public string? ThumbnailCloudKey { get; set; }
    public string? PrepareError { get; set; }
    public string? UploadError { get; set; }
    public bool Prepared => PrepareError == null && !string.IsNullOrEmpty(StagedPath);
    public bool Uploaded => UploadError == null && Prepared;
}

public sealed class UploadResult
{
    public bool Success { get; init; }
    public string RoomKey { get; init; } = "";
    public int ImageCount { get; init; }
    public int VideoCount { get; init; }
    public int FailedMediaCount { get; init; }
    public bool ManifestWritten { get; init; }
    public bool LogWritten { get; init; }
    public bool HasPendingRetry { get; init; }
    public string Message { get; init; } = "";
    public string? Warning { get; init; }
}

public sealed class PendingMediaJob
{
    public string RoomKey { get; set; } = "";
    public string RoomNo { get; set; } = "";
    public int Tower { get; set; }
    public string Landlord { get; set; } = "";
    public string Layout { get; set; } = "";
    public int Price { get; set; }
    public string Password { get; set; } = "";
    public string Remark { get; set; } = "";
    public string Status { get; set; } = "available";
    public int Revision { get; set; }
    public List<string> ExistingMediaNames { get; set; } = new();
    public List<PendingMediaItem> FailedMedia { get; set; } = new();
    public string CreatedAt { get; set; } = "";
}

public sealed class PendingMediaItem
{
    public string SourcePath { get; set; } = "";
    public string MediaName { get; set; } = "";
    public string StagedPath { get; set; } = "";
    public string CloudKey { get; set; } = "";
    public string ContentType { get; set; } = "";
    public long Size { get; set; }
    public MediaKind Kind { get; set; }
}

public sealed class PendingWrite
{
    public string Kind { get; set; } = "";
    public string RoomKey { get; set; } = "";
    public string? RoomNo { get; set; }
    public int Tower { get; set; }
    public double UpdatedAt { get; set; }
    public int Revision { get; set; }
    public int MediaCount { get; set; }
    public string Op { get; set; } = "";
    public string Detail { get; set; } = "";
    public string CreatedAt { get; set; } = "";
}
