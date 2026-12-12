using System.Text;

namespace GongyuPcUploader.Services;

public sealed class RoomKeyParseException : Exception
{
    public RoomKeyParseException(string message) : base(message) { }
}

public readonly record struct ParsedRoom(string RoomNo, int Tower, string RoomKey, bool HadFullWidthPrefix)
{
    public string DisplayKey => RoomKey;
}

public static class RoomKeyParser
{
    private static readonly char[] Illegal = { '/', ':', '\\', '?', '%', '*', '|', '"', '<', '>' };

    /// <summary>
    /// 与 iOS HouseEditView.performSave / cleanRoomNoText / computeNewRoomKey 同口径：
    /// 新增必须带 1-/2- 前缀；roomNo 去掉前缀但保留其他字符；roomKey 只替换非法字符为 -。
    /// </summary>
    public static ParsedRoom Parse(string raw)
    {
        var original = (raw ?? "").Trim();
        var hadFullWidth = original.Contains('－');
        var trimmed = original
            .Replace('－', '-')
            .Replace('—', '-')
            .Replace('–', '-');

        if (!trimmed.StartsWith("1-", StringComparison.Ordinal) &&
            !trimmed.StartsWith("2-", StringComparison.Ordinal))
        {
            throw new RoomKeyParseException("房号必须以座号前缀开头：1- 或 2-（如 1-2334上、2-1418下）");
        }

        var tower = trimmed[0] == '2' ? 2 : 1;
        var roomNo = trimmed[2..].Trim();
        if (string.IsNullOrWhiteSpace(roomNo))
            throw new RoomKeyParseException("请填写房号");

        var keyBody = roomNo;
        var sb = new StringBuilder(keyBody.Length);
        foreach (var ch in keyBody)
            sb.Append(Illegal.Contains(ch) ? '-' : ch);

        var roomKey = $"{tower}-{sb}";
        return new ParsedRoom(roomNo, tower, roomKey, hadFullWidth);
    }

    public static string NormalizeForKey(string roomKey)
    {
        var sb = new StringBuilder(roomKey.Length);
        foreach (var ch in roomKey)
            sb.Append(Illegal.Contains(ch) ? '-' : ch);
        return sb.ToString();
    }
}
