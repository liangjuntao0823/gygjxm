using GongyuPcUploader.Models;

namespace GongyuPcUploader.Services;

/// <summary>
/// 服务器房源索引：从 /api/house/houses 拉全量房源，聚合出「房号清单」与「房东 / 户型候选」，
/// 供新增房源页做即时查重与下拉选择。与手机端 knownLandlords / knownLayouts 同口径。
/// </summary>
public sealed class CloudHouseIndex
{
    public int RoomCount { get; set; }
    public List<string> RoomKeys { get; set; } = new();
    public List<string> Landlords { get; set; } = new();
    public List<string> Layouts { get; set; } = new();
    public double FetchedAt { get; set; }
    /// <summary>部分房源读取失败（网络抖动等），候选可能不全。</summary>
    public bool Partial { get; set; }

    public bool Contains(string roomKey) =>
        RoomKeys.Contains(roomKey, StringComparer.Ordinal);
}

public static class CloudHouseIndexService
{
    public static string CachePath => Path.Combine(AppPaths.Root, "cloud-index.json");

    public static CloudHouseIndex? LoadCache()
    {
        try
        {
            if (!File.Exists(CachePath)) return null;
            var json = File.ReadAllText(CachePath);
            var index = JsonDefaults.Deserialize<CloudHouseIndex>(json);
            if (index == null || index.RoomKeys.Count == 0) return null;
            return index;
        }
        catch
        {
            return null;
        }
    }

    /// <summary>服务器版：一次拉全量房源清单，直接聚合房东/户型候选。</summary>
    public static async Task<CloudHouseIndex> RefreshAsync(ServerHouseClient client, CancellationToken ct = default)
    {
        var records = await client.ListHousesAsync(ct);
        var rooms = records.Select(r => new ManifestRoom
        {
            RoomKey = r.RoomKey,
            RoomNo = r.RoomNo,
            Tower = r.Tower,
            UpdatedAt = r.UpdatedAt,
            Revision = r.Revision,
            MediaCount = r.MediaNames.Count
        }).ToList();
        var index = Build(records, rooms);
        await SaveCacheAsync(index);
        return index;
    }

    public static CloudHouseIndex Build(
        IEnumerable<CloudHouseRecord> records,
        IEnumerable<ManifestRoom> rooms,
        bool partial = false)
    {
        var list = records.ToList();
        var roomList = rooms.ToList();
        var landlordCounts = list
            .Select(r => (r.Landlord ?? "").Trim())
            .Where(v => v.Length > 0)
            .GroupBy(v => v, StringComparer.Ordinal)
            .OrderByDescending(g => g.Count())
            .ThenBy(g => g.Key, StringComparer.Ordinal)
            .Select(g => g.Key)
            .ToList();

        var layoutCounts = list
            .Select(r => (r.Layout ?? "").Trim())
            .Where(v => v.Length > 0)
            .GroupBy(v => v, StringComparer.Ordinal)
            .OrderByDescending(g => g.Count())
            .ThenBy(g => g.Key, StringComparer.Ordinal)
            .Select(g => g.Key)
            .ToList();

        var roomKeys = list.Select(r => r.RoomKey)
            .Concat(roomList.Select(r => r.RoomKey))
            .Where(k => !string.IsNullOrWhiteSpace(k))
            .Distinct(StringComparer.Ordinal)
            .ToList();

        return new CloudHouseIndex
        {
            RoomCount = Math.Max(list.Count, roomList.Count),
            RoomKeys = roomKeys,
            Landlords = landlordCounts,
            Layouts = layoutCounts,
            FetchedAt = AppleTime.Now(),
            Partial = partial
        };
    }

    private static async Task SaveCacheAsync(CloudHouseIndex index)
    {
        try
        {
            AppPaths.EnsureDirectories();
            await File.WriteAllTextAsync(CachePath, JsonDefaults.Serialize(index));
        }
        catch
        {
            // 缓存写失败不影响本次使用。
        }
    }
}
