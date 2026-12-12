//
//  MeterModels.swift
//  公寓管家 · 电表监控数据模型
//  纯自用：仅读取展示官方电表数据（余额/累计/状态/抄表时间），不涉及任何充值资金逻辑
//

import Foundation

/// 一台电表的本地产量数据（清单 + 最近一次查询结果）
struct MeterLedger: Codable, Identifiable, Equatable {
    var id: String { uid }
    var uid: String          // 电表用户号（官方 electricUserUid）
    var room: String         // 备注房号（空 = 未绑定，列表第一行不显示）
    var shengyu: Double      // 剩余电量（度）
    var leiji: Double        // 累计用量（度）
    var zhuangtai: String    // 合闸 / 拉闸
    var shijian: String      // 最新抄表时间（原始字符串，如 2026-10-28 14:39:22）
    var lastRefresh: Date?   // 本机最后成功刷新时间
    var history: [MeterHistoryPoint]?   // 用电趋势快照（每次成功刷新追加，旧数据无此字段兼容解码）

    /// 按户号规则自动识别的房号（为空表示识别不了）。
    var autoRoom: String { MeterRoomRule.format(uid: uid) }

    /// 展示房号：手动备注优先，没备注就用自动识别；不会把户号当房号。
    var displayRoom: String {
        let manual = room.trimmingCharacters(in: .whitespacesAndNewlines)
        if !manual.isEmpty && manual != uid { return manual }
        return autoRoom
    }

    /// 需要显示名称时的兜底：房号 → 户号。
    var roomOrUID: String { displayRoom.isEmpty ? uid : displayRoom }
    /// v2.39：是否置顶（可选字段——旧 meters.json 没有此键，用可选类型保证兼容解码；nil/false 都算未置顶）
    var pinned: Bool?

    init(uid: String, room: String = "", shengyu: Double = 0, leiji: Double = 0,
         zhuangtai: String = "合闸", shijian: String = "", lastRefresh: Date? = nil,
         history: [MeterHistoryPoint]? = nil, pinned: Bool = false) {
        self.uid = uid
        self.room = room
        self.shengyu = shengyu
        self.leiji = leiji
        self.zhuangtai = zhuangtai
        self.shijian = shijian
        self.lastRefresh = lastRefresh
        self.history = history
        self.pinned = pinned ? true : nil
    }

    var isPinned: Bool { pinned == true }
    var isOff: Bool { zhuangtai == "拉闸" }
    func isLow(threshold: Double) -> Bool { !isOff && shengyu < threshold }
}

/// 用电趋势单点：时间戳 + 剩余电量 + 累计用量
struct MeterHistoryPoint: Codable, Equatable {
    let t: TimeInterval   // 记录时间（Unix 秒）
    let s: Double         // 剩余电量
    let l: Double         // 累计用量
}

/// 官方返回的单表查询结果（electricMeterQuery）
struct MeterQueryResult: Codable {
    let shengyu: String
    let leiji: String
    let zhuangtai: String
    let shijian: String
}

/// 官方返回的充值记录（electricPayRecordList 单条）
struct MeterPayRecord: Codable, Identifiable, Equatable {
    var id: Int { paymentId }
    let paymentId: Int
    let paymentOrder: String
    let paymentCreateDate: String
    let paymentPayMoney: String
    let paymentPayDate: String
    let paymentPayStuts: String
    let paymentMeterId: String

    /// 状态 1 = 支付成功
    var paid: Bool { paymentPayStuts == "1" }
    var amountText: String { "¥" + paymentPayMoney }
}

/// 电表数据源方案（设置页可切换）
enum MeterProviderKind: String, Codable, CaseIterable {
    case direct = "direct"      // 直连官方接口（默认，已验证无签名，仅需微信 UA）
    case webView = "webview"    // WebView 页面环境执行接口（官方只放行页面请求时的兜底）
    var label: String {
        switch self {
        case .direct: return "直连接口（推荐）"
        case .webView: return "网页抓取（兜底）"
        }
    }
}

/// 批量刷新结果：成功台数 + 失败户号清单（v2.4：失败户由调用方决定是否重刷/提示）
struct MeterRefreshOutcome {
    let okCount: Int
    let failedUIDs: [String]
}

/// 把 App 内新增的电表同步写入公众号绑定列表后的结果
enum MeterBindOutcome: Equatable {
    case created      // 本次新绑定成功
    case already      // 公众号里本来就有，无需重复绑定
}

/// App 删除电表时对公众号绑定记录的处理结果
enum MeterUnbindOutcome: Equatable {
    case deleted      // 公众号里已删除
    case notBound     // 公众号里本来就没有
}

/// 电表数据源统一协议：直连与 WebView 兜底共用同一出口
@MainActor
protocol MeterQuerying {
    /// 把户号写入公众号“添加绑定”同一接口，保证 App 加表后公众号可见
    func bindMeter(store: MeterStore, uid: String) async throws -> MeterBindOutcome
    /// 从公众号当前微信身份下删除对应绑定（官方叉号同一接口 delBindmeter）
    func unbindMeter(store: MeterStore, uid: String) async throws -> MeterUnbindOutcome
    func fetchBindings(store: MeterStore) async throws -> [String]
    func refreshAll(store: MeterStore, progress: @escaping (Int, Int, String) -> Void) async throws -> MeterRefreshOutcome
    func query(store: MeterStore, uid: String) async throws -> MeterQueryResult
    func payRecords(store: MeterStore, uid: String) async throws -> [MeterPayRecord]
}

/// 服务器地址清洗：用户常从聊天/命令里复制地址，末尾可能混入反引号、引号或 %60。
/// 这些字符会让 URL 变成 `/api/...%60`，最终 404，但界面上仍显示旧缓存版本。
enum EndpointSanitizer {
    static func clean(_ raw: String?) -> String {
        var s = (raw ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let junk = CharacterSet(charactersIn: "`'\"“”‘’")
        s = s.trimmingCharacters(in: junk)
        if s.hasSuffix("%60") { s.removeLast(3) }
        s = s.trimmingCharacters(in: junk)
        s = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return s
    }
}

/// 电表户号 → 房号的统一规则（与服务端 server/meter-watch/meter_room.py 保持一致）。
/// 6 位数字：01=1座、02=2座；中间两位楼层，最后两位房号。
/// 1 座 4–24 楼每层 64 间（01–63 正常，64=43A）；
/// 2 座 4–9 楼每层 23 间（01–23）；10–21 楼每层 25 间（01–24 正常，25=11A）。
/// 房号统一紧凑写法：1座401、1座443A、2座1011A。
enum MeterRoomRule {
    static func format(uid: String) -> String {
        let u = uid.trimmingCharacters(in: .whitespacesAndNewlines)
        guard u.count == 6, u.allSatisfy({ $0.isNumber }) else { return "" }
        let chars = Array(u)
        let prefix = String(chars[0...1])
        guard prefix == "01" || prefix == "02" else { return "" }
        guard let floor = Int(String(chars[2...3])),
              let unit = Int(String(chars[4...5])) else { return "" }
        let tower = prefix == "01" ? "1座" : "2座"
        if prefix == "01" {
            guard (4...24).contains(floor), (1...64).contains(unit) else { return "" }
            if unit == 64 { return tower + "\(floor)43A" }
            return tower + "\(floor)" + String(format: "%02d", unit)
        }
        if (4...9).contains(floor), (1...23).contains(unit) {
            return tower + "\(floor)" + String(format: "%02d", unit)
        }
        if (10...21).contains(floor), (1...25).contains(unit) {
            if unit == 25 { return tower + "\(floor)11A" }
            return tower + "\(floor)" + String(format: "%02d", unit)
        }
        return ""
    }

    /// 旧规则：后四位原样拼；只有 1 座尾号 64 映射 43A。
    /// 仅用于识别本地历史数据，不能用于新显示。
    static func legacyFormat(uid: String) -> String {
        let u = uid.trimmingCharacters(in: .whitespacesAndNewlines)
        guard u.count == 6, u.allSatisfy({ $0.isNumber }) else { return "" }
        let chars = Array(u)
        let prefix = String(chars[0...1])
        guard prefix == "01" || prefix == "02" else { return "" }
        let tower = prefix == "01" ? "1座" : "2座"
        let suffix = String(u.suffix(4))
        if prefix == "01" && suffix.hasSuffix("64") {
            return tower + String(chars[2...3]) + "43A"
        }
        return tower + suffix
    }

    /// 本地备注是否只是旧规则的自动结果；是则迁移为空，让新规则接管显示。
    static func isLegacyAutoRoom(uid: String, room: String) -> Bool {
        let stored = room.trimmingCharacters(in: .whitespacesAndNewlines)
        let legacy = legacyFormat(uid: uid)
        let current = format(uid: uid)
        return !stored.isEmpty && stored == legacy && legacy != current
    }
}

/// 电表板块设置（本地持久化 + 随备份迁移）
struct MeterSettings: Codable {
    var queryLink: String = ""      // 电表查询链接（用户可自定义更换，解析出 openId）
    var openId: String = ""         // 从链接解析出的微信身份
    var provider: MeterProviderKind = .direct
    var lowThreshold: Double = 30   // 低电量阈值（度），默认 30，可自行输入
    var autoRefreshMinutes: Int = 30 // 定时自动刷新间隔（分钟），默认 30
    var autoRefreshEnabled: Bool = false // 定时刷新开关，默认关
    var lowAlertEnabled: Bool = true  // 历史兼容字段：本机低电量通知已停用，实际告警走服务器 Bark

    // MARK: 云端值守（gygj-cs 试验功能）
    // 必须用 Optional 存储属性：旧版 settings.json 缺这些键时，合成 Decodable 才不会因缺键解码失败（nil 即默认）。
    var cloudEnabledRaw: Bool?    // 云端值守总开关（nil/false=关，保持纯手动刷新模式）
    var cloudEndpointRaw: String? // 云端同步地址（nil/空白=回退 MeterCloudConfig.defaultEndpoint）
    var barkEndpointRaw: String? // BARK 专用服务器地址（nil/空白=跟随 cloudEndpoint，默认留空）
    var cloudPollMinutesRaw: Int? // 云端值守服务器轮询间隔（分钟，nil=默认 60；读写统一用 cloudPollMinutes）
    var cloudPollModeRaw: String? // 轮询模式：interval=按小时；fixed=每天固定时间（nil=interval）
    var cloudFixedTimeRaw: String? // 固定轮询时间 HH:mm（nil=08:00）

    /// 云端值守开关（UI 与同步逻辑统一使用该便利属性）
    var cloudWatchEnabled: Bool {
        get { cloudEnabledRaw == true }
        set { cloudEnabledRaw = newValue }
    }

    /// 实际生效的云端地址（去首尾空白，空值回退默认服务器）
    var cloudEndpoint: String {
        get {
            let v = EndpointSanitizer.clean(cloudEndpointRaw)
            return v.isEmpty ? MeterCloudConfig.defaultEndpoint : v
        }
        set { cloudEndpointRaw = EndpointSanitizer.clean(newValue) }
    }

    /// 云端值守服务器轮询间隔（分钟）：旧数据 nil 回退 60，统一夹到 60～720 分钟（1～12 小时）
    var cloudPollMinutes: Int {
        get { max(60, min(720, cloudPollMinutesRaw ?? 60)) }
        set { cloudPollMinutesRaw = max(60, min(720, newValue)) }
    }

    /// 云端轮询模式：interval（按小时间隔）/ fixed（每天固定 HH:mm），二选一。
    var cloudPollMode: String {
        get { cloudPollModeRaw == "fixed" ? "fixed" : "interval" }
        set { cloudPollModeRaw = newValue == "fixed" ? "fixed" : "interval" }
    }

    /// 固定轮询时间，默认 08:00；非法值自动回退。
    var cloudFixedTime: (hour: Int, minute: Int) {
        let raw = cloudFixedTimeRaw ?? "08:00"
        let parts = raw.split(separator: ":")
        guard parts.count == 2,
              let h = Int(parts[0]), let m = Int(parts[1]),
              (0...23).contains(h), (0...59).contains(m) else { return (8, 0) }
        return (h, m)
    }

    var cloudFixedTimeText: String {
        let t = cloudFixedTime
        return String(format: "%02d:%02d", t.hour, t.minute)
    }

    mutating func setCloudFixedTime(hour: Int, minute: Int) {
        let h = max(0, min(23, hour))
        let m = max(0, min(59, minute))
        cloudFixedTimeRaw = String(format: "%02d:%02d", h, m)
    }

    static let `default` = MeterSettings()
}

/// 电表云端值守常量（长期令牌只存 Keychain，不进 Codable settings、不进备份与 git）
enum MeterCloudConfig {
    static let defaultEndpoint = "http://your-server.example.com:8082"
    /// 非 MainActor 可读的服务器地址缓存（MeterStore 加载/保存设置时同步写入），
    /// 供 CloudOps / 分享扩展等后台路径使用，避免跨 actor 读 @Published 设置。
    static let endpointCacheKey = "meter.cloud.endpoint"
    /// 是否由用户显式填写过服务器地址（不是 defaultEndpoint 兜底值）。
    /// 新装/断开后为 false，用于避免“地址为空却显示已接入服务器/已绑定令牌”。
    static let endpointConfiguredKey = "meter.cloud.endpointConfigured"

    nonisolated static func persistedEndpoint() -> String {
        var s = EndpointSanitizer.clean(SharedBridge.defaults.string(forKey: endpointCacheKey))
        if s.isEmpty { s = defaultEndpoint }
        if !s.hasPrefix("http://"), !s.hasPrefix("https://") { s = "http://" + s }
        while s.hasSuffix("/") { s.removeLast() }
        return s.isEmpty ? defaultEndpoint : s
    }
    static let tokenKey = "meter.cloud.token"             // KeychainStore account
    static let wasEnabledKey = "meter.cloud.wasEnabled"   // UserDefaults：关开关时补发一次 enabled=false
    static let dirtyKey = "meter.cloud.dirty"             // UserDefaults：上次同步失败、待补推
    static let enterPullThrottle: TimeInterval = 3        // 仅合并同一次进入的重复 onAppear；用户每次进看板都自动拉取云端快照
}
