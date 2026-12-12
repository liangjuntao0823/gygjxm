using System.Text.Json.Serialization;

namespace GongyuPcUploader.Models;

/// <summary>与 iOS CloudHouseRecord 完全同构。updatedAt 为 Apple 参考日期秒数。</summary>
public sealed class CloudHouseRecord
{
    [JsonPropertyName("roomKey")] public string RoomKey { get; set; } = "";
    [JsonPropertyName("roomNo")] public string RoomNo { get; set; } = "";
    [JsonPropertyName("tower")] public int Tower { get; set; }
    [JsonPropertyName("landlord")] public string Landlord { get; set; } = "";
    [JsonPropertyName("layout")] public string Layout { get; set; } = "";
    [JsonPropertyName("price")] public int Price { get; set; }
    [JsonPropertyName("password")] public string Password { get; set; } = "";
    [JsonPropertyName("remark")] public string Remark { get; set; } = "";
    [JsonPropertyName("status")] public string Status { get; set; } = "available";
    [JsonPropertyName("updatedAt")] public double UpdatedAt { get; set; }
    [JsonPropertyName("updatedBy")] public string UpdatedBy { get; set; } = "";
    [JsonPropertyName("mediaNames")] public List<string> MediaNames { get; set; } = new();
    [JsonPropertyName("revision")] public int Revision { get; set; }

    // 服务器接口用的附加信息；旧 COS JSON 不含这些字段，[JsonIgnore] 保证不污染旧格式。
    [JsonIgnore] public string HouseUid { get; set; } = "";
    [JsonIgnore] public string UpdatedAtIso { get; set; } = "";
    [JsonIgnore] public List<ServerMediaRef> ServerMedia { get; set; } = new();
}

/// <summary>服务器房源媒体引用（/api/house/houses 返回的 media 数组）。</summary>
public sealed class ServerMediaRef
{
    public string ObjectKey { get; set; } = "";
    public string FileName { get; set; } = "";
    public string Kind { get; set; } = "image";
    public int SortOrder { get; set; }
    /// <summary>服务器按同房源 SHA-256 命中已有媒体时返回 true；回滚时不能删这份共享文件。</summary>
    public bool Deduplicated { get; set; }
}

public sealed class LedgerFieldChange
{
    [JsonPropertyName("field")] public string Field { get; set; } = "";
    [JsonPropertyName("oldValue")] public string OldValue { get; set; } = "";
    [JsonPropertyName("newValue")] public string NewValue { get; set; } = "";
}

public sealed class LedgerEvent
{
    [JsonPropertyName("id")] public string Id { get; set; } = "";
    [JsonPropertyName("date")] public double Date { get; set; }
    [JsonPropertyName("operatorName")] public string OperatorName { get; set; } = "pc端";
    [JsonPropertyName("action")] public string Action { get; set; } = "";
    [JsonPropertyName("detail")] public string Detail { get; set; } = "";
    [JsonPropertyName("fieldChanges")] public List<LedgerFieldChange> FieldChanges { get; set; } = new();
    [JsonPropertyName("migrated")] public bool Migrated { get; set; }
}

public sealed class LedgerFile
{
    [JsonPropertyName("roomKey")] public string RoomKey { get; set; } = "";
    [JsonPropertyName("revision")] public long Revision { get; set; }
    [JsonPropertyName("events")] public List<LedgerEvent> Events { get; set; } = new();
}

public sealed class ManifestRoom
{
    [JsonPropertyName("roomKey")] public string RoomKey { get; set; } = "";
    [JsonPropertyName("roomNo")] public string RoomNo { get; set; } = "";
    [JsonPropertyName("tower")] public int Tower { get; set; }
    [JsonPropertyName("updatedAt")] public double UpdatedAt { get; set; }
    [JsonPropertyName("revision")] public int Revision { get; set; }
    [JsonPropertyName("mediaCount")] public int MediaCount { get; set; }
    // v1.2.2：与 iOS 同一套指纹。缺了这两个字段时，电脑端每写一次清单都会把手机端
    // 回填的指纹全部抹掉（反序列化丢未知字段 → 序列化整份重写），手机端只能退回全量比对。
    [JsonPropertyName("mediaHash")] public string? MediaHash { get; set; }
    [JsonPropertyName("fieldsHash")] public string? FieldsHash { get; set; }
}

public sealed class ManifestFile
{
    [JsonPropertyName("version")] public int Version { get; set; } = 1;
    [JsonPropertyName("revision")] public int Revision { get; set; }
    [JsonPropertyName("generatedAt")] public double GeneratedAt { get; set; }
    [JsonPropertyName("rooms")] public List<ManifestRoom> Rooms { get; set; } = new();
}

public sealed class CloudOpsRecord
{
    [JsonPropertyName("t")] public string Time { get; set; } = "";
    [JsonPropertyName("op")] public string Op { get; set; } = "";
    [JsonPropertyName("room")] public string Room { get; set; } = "";
    [JsonPropertyName("user")] public string User { get; set; } = "";
    [JsonPropertyName("detail")] public string Detail { get; set; } = "";
}
