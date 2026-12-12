using System.Security.Cryptography;
using System.Text;
using GongyuPcUploader.Models;

namespace GongyuPcUploader.Services;

/// <summary>
/// 总清单指纹，算法与 iOS CloudManifestFingerprint 完全一致（逐字节同口径）：
/// - mediaHash：媒体名归一化（小写、.mov → .mp4）后去重排序，用 \n 拼接，SHA256 取 hex 前 16 位
/// - fieldsHash：房号、座、房东、户型、租金、密码、备注、状态 各 trim 后用 \u001F 拼接，SHA256 取 hex 前 16 位
/// 手机端靠这两个值判断「这套房要不要拉明细」，两端算法必须一致，否则每次都会误判为有变化。
/// </summary>
public static class ManifestFingerprint
{
    public static string? MediaHash(IEnumerable<string> mediaNames)
    {
        var canonical = mediaNames
            .Select(CanonicalName)
            .Where(v => v.Length > 0)
            .Distinct(StringComparer.Ordinal)
            .OrderBy(v => v, StringComparer.Ordinal);
        return Sha16(string.Join("\n", canonical));
    }

    public static string? FieldsHash(CloudHouseRecord record) => FieldsHash(
        record.RoomNo,
        record.Tower.ToString(),
        record.Landlord,
        record.Layout,
        record.Price.ToString(),
        record.Password,
        record.Remark,
        record.Status);

    public static string? FieldsHash(
        string roomNo,
        string tower,
        string landlord,
        string layout,
        string price,
        string password,
        string remark,
        string status)
    {
        var fields = new[] { roomNo, tower, landlord, layout, price, password, remark, status }
            .Select(v => (v ?? "").Trim());
        return Sha16(string.Join("\u001F", fields));
    }

    /// <summary>iOS MediaNaming.canonicalKey：小写；.mov 统一成 .mp4。</summary>
    public static string CanonicalName(string name)
    {
        var lower = (name ?? "").Trim().ToLowerInvariant();
        if (lower.Length == 0) return "";
        if (lower.EndsWith(".mov", StringComparison.Ordinal))
            return lower[..^4] + ".mp4";
        return lower;
    }

    private static string Sha16(string input)
    {
        var digest = SHA256.HashData(Encoding.UTF8.GetBytes(input));
        return Convert.ToHexString(digest)[..16].ToLowerInvariant();
    }
}
