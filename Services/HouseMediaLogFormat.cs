namespace GongyuPcUploader.Services;

/// <summary>与 iOS HouseLedgerFormat / HouseMediaLogFormat 文案逐字对齐。</summary>
public static class HouseMediaLogFormat
{
    public static string MediaSummary(int images, int videos)
    {
        var parts = new List<string>();
        if (images > 0) parts.Add($"图片 {images} 个");
        if (videos > 0) parts.Add($"视频 {videos} 个");
        return string.Join("、", parts);
    }

    public static string NewHouseLedgerDetail(int images, int videos)
    {
        var summary = MediaSummary(images, videos);
        return summary.Length == 0 ? "新建房源，无媒体" : $"新建房源，{summary}";
    }

    public static string FailureReason(string? raw)
    {
        var text = (raw ?? "").Trim();
        foreach (var prefix in new[] { "上传失败：", "上传失败:", "错误：", "错误:" })
        {
            if (text.StartsWith(prefix, StringComparison.Ordinal))
            {
                text = text[prefix.Length..];
                break;
            }
        }

        if (text.Contains("转码", StringComparison.Ordinal)) return "视频转码失败";
        if (text.Contains("网络", StringComparison.Ordinal)) return "网络不可用";
        if (text.Contains("文件不存在", StringComparison.Ordinal)) return "本地文件不存在";
        return text.Length == 0 ? "媒体上传失败" : text;
    }

    public static string FailureDetail(int images, int videos, string? error)
    {
        var counts = new List<string>();
        if (images > 0) counts.Add($"图片{images}个");
        if (videos > 0) counts.Add($"视频{videos}个");
        var reason = FailureReason(error);
        var reasonText = reason.StartsWith("因", StringComparison.Ordinal) ? reason : $"因{reason}";
        return (counts.Count == 0 ? "" : string.Join("，", counts) + "，") +
               $"错误原因：{reasonText}，已加入本机待重试媒体";
    }

    public static string RetryDetail(int fileCount, bool ledgerWritten) =>
        $"{Math.Max(0, fileCount)}个媒体补传成功" + (ledgerWritten ? "，服务器账本已写入" : "");
}
