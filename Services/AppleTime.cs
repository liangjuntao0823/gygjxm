namespace GongyuPcUploader.Services;

/// <summary>
/// iOS 的 JSONEncoder 默认日期策略：以 2001-01-01 00:00:00 UTC 为参考的秒数。
/// 不要用 Unix 秒，否则手机端 decode 会得到离谱日期并触发冲突处理。
/// </summary>
public static class AppleTime
{
    private static readonly DateTimeOffset Reference = new(2001, 1, 1, 0, 0, 0, TimeSpan.Zero);

    public static double Now() => (DateTimeOffset.UtcNow - Reference).TotalSeconds;

    public static DateTimeOffset ToDate(double value) => Reference.AddSeconds(value);

    /// <summary>服务器返回的 ISO8601 时间（如 2026-12-02T20:24:39+08:00）转 Apple 秒。</summary>
    public static double FromIso(string? value)
    {
        if (string.IsNullOrWhiteSpace(value)) return 0;
        if (DateTimeOffset.TryParse(value, System.Globalization.CultureInfo.InvariantCulture,
                System.Globalization.DateTimeStyles.AssumeUniversal, out var parsed))
            return (parsed.ToUniversalTime() - Reference).TotalSeconds;
        return 0;
    }

    public static string Format(double value) =>
        ToDate(value).ToLocalTime().ToString("yyyy-MM-dd HH:mm");
}
