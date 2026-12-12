using System.Text;
using System.Text.RegularExpressions;

namespace GongyuPcUploader.Services;

/// <summary>
/// 从微信复制来的房源文字解析结果（纯本地，不联网、不上传、不写日志）。
/// 只描述「识别到了什么」，回填时只填空白字段，不覆盖用户已输入的内容。
/// </summary>
public sealed class ClipboardHouseResult
{
    public string? RoomNo { get; set; }
    public int? Tower { get; set; }
    /// <summary>原文没写座号，按表单当前座号兜底</summary>
    public bool TowerGuessed { get; set; }
    public string? Layout { get; set; }
    public int? Price { get; set; }
    public string? Landlord { get; set; }
    /// <summary>available / rented</summary>
    public string? Status { get; set; }
    public string? Password { get; set; }
    public string? Remark { get; set; }

    /// <summary>
    /// 是否算“识别到房源”。房东有“默认业主”兜底，不能作为判断依据，
    /// 所以这里只看房号 / 租金 / 户型 / 密码。
    /// </summary>
    public bool IsMeaningful =>
        RoomNo != null || Price != null || Layout != null || Password != null;

    public int FieldCount =>
        new[] { RoomNo != null, Layout != null, Price != null, Landlord != null,
                Status != null, Password != null, Remark != null }.Count(x => x);

    /// <summary>给界面用的一行摘要</summary>
    public string Describe()
    {
        var parts = new List<string>();
        if (RoomNo != null) parts.Add($"房号 {RoomNo}{(TowerGuessed ? "（按当前座号）" : "")}");
        if (Layout != null) parts.Add($"户型 {Layout}");
        if (Price != null) parts.Add($"租金 {Price}");
        if (Landlord != null) parts.Add($"房东 {Landlord}");
        if (Status != null) parts.Add(Status == "rented" ? "状态 已出租" : "状态 待租");
        if (Password != null) parts.Add($"密码 {Password}");
        if (Remark != null) parts.Add($"备注 {Remark}");
        return parts.Count == 0 ? "没有识别到房源信息" : string.Join(" · ", parts);
    }
}

/// <summary>
/// 规则解析器：对齐 iOS「从剪贴板导入房源」的同一套规则。
/// 按中介口语的短格式（「1234 上层 900 12345678」）与带标签长文本
/// （「租金900、密码66668888、房东康」）两套写法识别，识别不到就留空，不硬凑。
/// </summary>
public static class ClipboardHouseParser
{
    private static readonly string[] UnitTypes =
    {
        "复式独立厨房", "中空复式", "独立厨房上层", "独立厨房下层",
        "单间上层", "单间下层", "双钥匙一套", "一房一厅", "两房一厅",
        "三房两厅", "单间", "复式", "平层", "三房", "两房"
    };

    private static readonly string[] ShortLandlords = { "汇", "罗", "何", "康" };

    private static readonly string[] FloorWords = { "一层", "二层", "上层", "下层", "上", "下" };

    private static readonly string[] IgnorePhrases = { "包物业费", "包物业" };

    private static readonly string[] AvailableWords =
    {
        "已退租", "退租", "未出租", "未租出", "空置", "待租", "未租", "还没租",
        "可租", "可带看", "招租", "空房", "吉屋", "空出"
    };

    private static readonly string[] RentedWords =
    {
        "已出租", "已租出", "已租", "租出去了", "租出", "已签", "签了",
        "已成交", "成交", "已定", "已订", "已售", "租掉",
        "已收定金", "定金已收"
    };

    private static readonly string[] RentJargon =
    {
        "出租", "招租", "直租", "放租", "转租", "合租", "整租", "租房",
        "看房", "带看", "入住", "免佣", "急租", "可看"
    };

    private static readonly string[] FieldKeywords =
    {
        "房东", "业主", "联系人", "密码", "备注", "户型", "租金", "月租",
        "房租", "价格", "房号", "房间", "座", "门锁"
    };

    private const string FloorSuffix = "(一层|二层|上层|下层|上|下)?";

    public static ClipboardHouseResult Parse(string? raw, int fallbackTower = 1)
    {
        var result = new ClipboardHouseResult();
        if (string.IsNullOrWhiteSpace(raw)) return result;

        var text = Normalize(raw);
        if (string.IsNullOrWhiteSpace(text)) return result;
        var flat = text.Replace("\n", " ");

        // 1) 房号（含座号、上/下层后缀）
        var hit = MatchRoom(flat, fallbackTower);
        if (hit != null)
        {
            result.RoomNo = hit.RoomNo;
            result.Tower = hit.Tower;
            result.TowerGuessed = hit.Guessed;
        }
        var roomDigits = RoomDigits(result.RoomNo);

        // 2) 租态（整段文本判，待租优先）
        result.Status = MatchStatus(flat);

        // 3) 租金
        result.Price = MatchPrice(flat, roomDigits);

        // 4) 密码（标签优先，再认独立数字串）
        result.Password = MatchPassword(flat, roomDigits, result.Price);

        // 5) 户型
        result.Layout = MatchLayout(flat);

        // 6) 分段扫描：单字房东、带标签房东、备注、忽略词
        var remarks = new List<string>();
        var labeledRemark = MatchRemark(text);
        if (labeledRemark != null) remarks.Add(labeledRemark);

        foreach (var seg in SplitSegments(text))
        {
            var t = seg.Trim();
            if (t.Length == 0) continue;

            // 6.1 包物业：整词忽略；段内剩余内容再判一次
            var ignored = IgnorePhrases.FirstOrDefault(t.Contains);
            if (ignored != null)
            {
                var rest = t;
                foreach (var p in IgnorePhrases) rest = rest.Replace(p, "");
                var restRemark = ClassifyRemark(rest);
                if (restRemark != null) remarks.Add(restRemark);
                continue;
            }
            // 6.2 独立成段的上下层词：已体现在房号后缀，跳过
            if (FloorWords.Contains(t)) continue;
            // 6.3 单字房东（汇/罗/何/康）
            var shortLandlord = MatchShortLandlord(t);
            if (shortLandlord != null && result.Landlord == null)
            {
                result.Landlord = shortLandlord;
                continue;
            }
            // 6.3 带标签房东（房东：康 / 房东叫阿强）
            var labeledLandlord = MatchLabeledLandlord(t);
            if (labeledLandlord != null && result.Landlord == null)
            {
                result.Landlord = labeledLandlord;
                continue;
            }
            // 6.4 段内以「备注」开头（备注:全屋定制）直接当备注，不参与其他归类
            if (t.StartsWith("备注"))
            {
                var rest = t.Replace("备注", "").Trim(' ', ':', '-', '\uFF1A');
                if (rest.Length > 0) remarks.Add(rest);
                continue;
            }
            // 6.5 其余不沾边的成词 → 备注
            var remark = ClassifyRemark(t);
            if (remark != null) remarks.Add(remark);
        }

        // 7) 业主直租/业主自租等明确说法
        if (result.Landlord == null &&
            Regex.IsMatch(flat, @"业主\s*(直租|自租|出租|放租|自住)"))
            result.Landlord = "业主";

        // 8) 规则兜底：没识别到房东一律默认业主（与 iOS 一致）
        result.Landlord ??= "业主";

        // 9) 备注去重后落字段
        var distinct = remarks.Distinct().ToList();
        if (distinct.Count > 0) result.Remark = string.Join(" / ", distinct);

        return result;
    }

    private sealed record RoomHit(string RoomNo, int Tower, bool Guessed);

    private static RoomHit? MatchRoom(string text, int fallbackTower)
    {
        // 带明确座号的三种写法
        var towered = new[]
        {
            $@"(?:米兰公馆|利保米兰公馆)?\s*([12])\s*座\s*([0-9]{{3,4}})\s*{FloorSuffix}",
            $@"([12])\s*-\s*([0-9]{{3,4}})\s*{FloorSuffix}",
            $@"(?:房号|房间)\s*:?\s*([12])\s*-\s*([0-9]{{3,4}})\s*{FloorSuffix}"
        };
        foreach (var pattern in towered)
        {
            var m = Regex.Match(text, pattern);
            if (!m.Success) continue;
            var digits = m.Groups[2].Value.Replace(" ", "");
            if (digits.Length == 0) continue;
            if (!int.TryParse(m.Groups[1].Value, out var tower)) continue;
            var suffix = NormalizeSuffix(m.Groups[3].Success ? m.Groups[3].Value : "");
            return new RoomHit($"{tower}-{digits}{suffix}", tower, false);
        }

        // 裸房号：段首 3~4 位数字 + 可选上下层（如「1234 上层」「1234下层900...」）
        var bare = new Regex($@"(?:^|[\s,，。；;、])([0-9]{{3,4}})\s*{FloorSuffix}");
        foreach (Match m in bare.Matches(text))
        {
            var digits = m.Groups[1].Value;
            // 排除「租金900」「密码6666」这类标签后的数字
            var preStart = Math.Max(0, m.Index - 6);
            var prefix = text.Substring(preStart, m.Index - preStart);
            if (new[] { "租金", "月租", "房租", "价格", "密码", "门锁" }.Any(prefix.Contains)) continue;
            var suffix = NormalizeSuffix(m.Groups[2].Success ? m.Groups[2].Value : "");
            return new RoomHit($"{fallbackTower}-{digits}{suffix}", fallbackTower, true);
        }
        return null;
    }

    /// <summary>一层/下层 → 下；二层/上层 → 上</summary>
    private static string NormalizeSuffix(string s) => s switch
    {
        "上层" or "二层" => "上",
        "下层" or "一层" => "下",
        _ => s
    };

    private static string? RoomDigits(string? roomNo)
    {
        if (string.IsNullOrEmpty(roomNo)) return null;
        // 去掉座号前缀再取数字（"2-1418下" → "1418"），避免把座号算进房号数字里
        var core = roomNo.Split('-').Last();
        var digits = new string(core.Where(char.IsDigit).ToArray());
        return digits.Length == 0 ? null : digits;
    }

    private static int? MatchPrice(string text, string? roomDigits)
    {
        var patterns = new[]
        {
            @"(?:租金|月租|房租|价格)\s*:?\s*约?\s*([0-9]{3,5})",
            @"([0-9]{3,5})\s*(?:元/月|元每月|元/月租|元|块)\s*(?:/月|每月)?",
            @"([0-9]{3,5})\s*/\s*月"
        };
        foreach (var pattern in patterns)
        {
            var m = Regex.Match(text, pattern);
            if (!m.Success) continue;
            if (!int.TryParse(m.Groups[1].Value, out var value)) continue;
            if (value is < 300 or > 30000) continue;
            // 不把房号数字当租金（带标签的「租金900」除外）
            if (roomDigits != null && value.ToString() == roomDigits && pattern != patterns[0]) continue;
            return value;
        }

        // 兜底：独立 3~4 位数字（前后不连数字，自动排除房号与 8 位密码串）
        if (roomDigits == null) return null;
        foreach (Match m in Regex.Matches(text, @"(?<![0-9])([0-9]{3,4})(?![0-9])"))
        {
            var digits = m.Groups[1].Value;
            if (!int.TryParse(digits, out var value)) continue;
            if (value is < 300 or > 30000) continue;
            if (digits == roomDigits) continue;
            return value;
        }
        return null;
    }

    private static string? MatchLayout(string text)
    {
        var flat = text.Replace(" ", "");
        foreach (var type in UnitTypes)
            if (flat.Contains(type)) return type;
        return null;
    }

    private static string? MatchShortLandlord(string t)
    {
        var s = t.Trim();
        return ShortLandlords.Contains(s) ? s : null;
    }

    private static string? MatchLabeledLandlord(string t)
    {
        var patterns = new[]
        {
            @"(?:房东|业主|联系人)\s*:\s*([\u4E00-\u9FFFA-Za-z]{1,4})",
            @"(?:房东|业主|联系人)\s*(?:是|叫|为)\s*([\u4E00-\u9FFFA-Za-z]{1,4})",
            // 「房东康」这种标签后不带冒号、直接跟单字房东的写法；只认已知单字名，避免把「房东说的」当人名
            @"(?:房东|业主|联系人)\s*([汇罗何康])(?=[\s,，。；;、]|$)"
        };
        foreach (var pattern in patterns)
        {
            var m = Regex.Match(t, pattern);
            if (!m.Success) continue;
            var name = m.Groups[1].Value.Trim();
            if (name.Length == 0) continue;
            // 标签后跟的是租赁行话/噪声词时不认人名
            var noise = RentJargon.Concat(new[] { "电话", "微信", "诚心", "诚意", "联系", "本人" });
            if (noise.Any(name.Contains)) continue;
            return name;
        }
        return null;
    }

    private static string? MatchStatus(string text)
    {
        if (AvailableWords.Any(text.Contains)) return "available";
        if (RentedWords.Any(text.Contains)) return "rented";
        return null;
    }

    private static string? MatchPassword(string text, string? roomDigits, int? price)
    {
        // 带标签：密码66668888 / 门锁密码：A1234#
        var labeled = Regex.Match(text,
            @"(?:门锁密码|房门密码|锁密码|密码)\s*:?\s*([0-9A-Za-z#*]{4,12})");
        if (labeled.Success)
        {
            var v = labeled.Groups[1].Value;
            if (v.Length > 0) return v;
        }

        // 无标签：独立 4~12 位数字串（如 12345678），排除房号、租金，多个候选取最长
        var candidates = new List<string>();
        foreach (Match m in Regex.Matches(text, @"(?<![0-9A-Za-z])([0-9]{4,12})(?![0-9A-Za-z])"))
        {
            var cand = m.Groups[1].Value;
            if (roomDigits != null && cand == roomDigits) continue;
            if (price != null && cand == price.Value.ToString()) continue;
            candidates.Add(cand);
        }
        return candidates.OrderByDescending(c => c.Length).FirstOrDefault();
    }

    private static string? MatchRemark(string text)
    {
        foreach (var line in text.Split('\n'))
        {
            var t = line.Trim();
            if (!t.StartsWith("备注")) continue;
            var rest = t.Replace("备注", "").Trim(' ', ':', '-', '\uFF1A');
            if (rest.Length > 0) return rest;
        }
        return null;
    }

    /// <summary>与房东、户型、租态都不沾边的成词 → 备注（押二付一、房子很差等）</summary>
    private static string? ClassifyRemark(string raw)
    {
        var s = raw.Trim();
        if (s.Length == 0 || s.Length > 40) return null;
        if (!Regex.IsMatch(s, @"[\u4E00-\u9FFF]")) return null;
        if (FieldKeywords.Any(s.Contains)) return null;
        if (FloorWords.Contains(s)) return null;
        if (AvailableWords.Concat(RentedWords).Any(s.Contains)) return null;
        if (UnitTypes.Any(s.Contains)) return null;
        if (RentJargon.Any(s.Contains)) return null;
        // 含 3~4 位连续数字的是房号/租金残留，不进备注
        if (Regex.IsMatch(s, @"[0-9]{3,4}")) return null;
        if (!s.Any(c => char.IsLetter(c) || char.IsDigit(c))) return null;
        return s;
    }

    /// <summary>按空白与常见中英文标点切段</summary>
    private static IEnumerable<string> SplitSegments(string text) =>
        Regex.Split(text, @"[ \t\n\r,，。；;、|]+")
             .Select(s => s.Trim())
             .Where(s => s.Length > 0);

    /// <summary>全角转半角数字、统一破折号/冒号/空格</summary>
    private static string Normalize(string raw)
    {
        var sb = new StringBuilder(raw.Length);
        foreach (var ch in raw)
        {
            if (ch >= '０' && ch <= '９') sb.Append((char)(ch - 0xFEE0));
            else if (ch == '\u3000') sb.Append(' ');
            else sb.Append(ch);
        }
        return sb.ToString()
            .Replace("－", "-")
            .Replace("—", "-")
            .Replace("：", ":")
            .Replace("\u3000", " ");
    }
}
