// ============================================================================
// 公寓管家 v1.83 核心逻辑自测（纯 Swift 脚本，无需 Xcode 工程）
//
// 运行方式（在你的 Mac 上，项目根目录）：
//     swift AgentTool/逻辑自测_Swift/CoreLogicTests.swift
//
// 说明：
//   - 这些逻辑与 App 内实现一一对应（同逻辑等价实现，见各段注释）；
//   - 目的：改代码后快速回归，防止「账本重建/媒体归一化/版本比较/链接校验」等
//     纯逻辑被改坏——不需要装 App、不需要真机。
//   - 全部通过会打印 "ALL PASSED（N 项）"；任何一项失败会打印断言内容并退出非 0。
// ============================================================================

import Foundation

// ---------- 通用断言 ----------
var passed = 0
var failed = 0
func expect(_ cond: Bool, _ name: String, file: String = #file, line: Int = #line) {
    if cond { passed += 1 }
    else { failed += 1; print("❌ FAIL: \(name)  @\(file):\(line)") }
}

// ============================================================================
// 1. 媒体名归一化（HouseListView.mediaNormKey 等价实现）
//    App 内：deletingPathExtension.lowercased()——「IMG_001.MOV」与「IMG_001.mp4」视为同一媒体
// ============================================================================
func mediaNormKey(_ name: String) -> String {
    (name as NSString).deletingPathExtension.lowercased()
}

expect(mediaNormKey("IMG_001.MOV") == "img_001", "1.1 mov 大写归一")
expect(mediaNormKey("IMG_001.mp4") == "img_001", "1.2 mp4 小写归一")
expect(mediaNormKey("IMG_001.mov") == mediaNormKey("IMG_001.MP4"), "1.3 mov/mp4 等价")
expect(mediaNormKey("1-2334上_1.jpg") == "1-2334上_1", "1.4 中文+下划线归一")
expect(mediaNormKey("photo") == "photo", "1.5 无扩展名原样")

// ============================================================================
// 2. 服务器 houses/ 媒体路径归组（v1.83 preflightMediaSnapshots 新增逻辑的等价实现）
//    输入：houses/<房号>/<文件> 列表 → 输出：房号 → 归一化文件名集合
// ============================================================================
func groupCloudMedia(_ objects: [String]) -> [String: Set<String>] {
    var out: [String: Set<String>] = [:]
    let prefix = "houses/"
    for raw in objects {
        var name = raw
        guard name.hasPrefix(prefix) else { continue }
        name.removeFirst(prefix.count)
        guard let slash = name.firstIndex(of: "/") else { continue }
        let roomKey = String(name[..<slash])
        guard !roomKey.isEmpty, !roomKey.hasPrefix("_") else { continue }
        let file = String(name[name.index(after: slash)...])
        guard !file.isEmpty else { continue }
        out[roomKey, default: []].insert(mediaNormKey(file))
    }
    return out
}

let cloudObjs = [
    "houses/1-2334上/IMG_1.jpg", "houses/1-2334上/IMG_2.MOV",
    "houses/1-2059/IMG_1.jpg", "houses/_system/x.txt", "houses/scattered.json",
]
let grouped = groupCloudMedia(cloudObjs)
expect(grouped["1-2334上"] == ["img_1", "img_2"], "2.1 房号归组+归一化")
expect(grouped["1-2059"] == ["img_1"], "2.2 第二套房归组")
expect(grouped["_system"] == nil, "2.3 系统保留目录跳过")
expect(grouped["scattered"] == nil, "2.4 根下散文件跳过")

// ============================================================================
// 3. 公告链接 scheme 校验（v1.83 新增逻辑的等价实现）
//    App 内：仅放行 http/https，其他 scheme 一律忽略
// ============================================================================
func isSafeLink(_ raw: String) -> Bool {
    guard !raw.isEmpty, let url = URL(string: raw),
          let scheme = url.scheme?.lowercased() else { return false }
    return scheme == "http" || scheme == "https"
}

expect(isSafeLink("https://share.example.com/x") == true, "3.1 https 放行")
expect(isSafeLink("http://abc.com") == true, "3.2 http 放行")
expect(isSafeLink("javascript:alert(1)") == false, "3.3 javascript 拒绝")
expect(isSafeLink("file:///etc/passwd") == false, "3.4 file 拒绝")
expect(isSafeLink("") == false, "3.5 空链接拒绝")
expect(isSafeLink("随便写的文字") == false, "3.6 无 scheme 拒绝")

// ============================================================================
// 4. 版本号比较（App.swift checkMinimumVersion 的等价实现）
//    规则：按「.」分段逐位比较，段数不足补 0；当前 < 最低 → 需要更新
// ============================================================================
func isLowerVersion(_ cur: String, _ min: String) -> Bool {
    func parts(_ v: String) -> [Int] { v.split(separator: ".").compactMap { Int($0) } }
    let c = parts(cur), m = parts(min)
    for i in 0..<max(c.count, m.count) {
        let cv = i < c.count ? c[i] : 0
        let mv = i < m.count ? m[i] : 0
        if cv < mv { return true }
        if cv > mv { return false }
    }
    return false
}

expect(isLowerVersion("1.82", "1.83") == true, "4.1 1.82 < 1.83 需更新")
expect(isLowerVersion("1.83", "1.83") == false, "4.2 相等不需更新")
expect(isLowerVersion("1.90", "1.83") == false, "4.3 更高不需更新")
expect(isLowerVersion("1.8", "1.83") == true, "4.4 段数不足补 0（1.8 < 1.83）")
expect(isLowerVersion("2.0", "1.99") == false, "4.5 主版本优先（2.0 > 1.99）")
expect(isLowerVersion("1.82.1", "1.83") == true, "4.6 三位版本正常比较")

// ============================================================================
// 5. 云账本记录编解码容错（CloudHouseRecord 等价结构）
//    云端 JSON 缺字段/类型异常时不应导致整个同步失败
// ============================================================================
struct CloudHouseRecord: Codable {
    let roomKey: String
    let roomNo: String
    var tower: Int?
    var landlord: String?
    var layout: String?
    var price: Int?
    var password: String?
    var remark: String?
    var status: String?
    var mediaNames: [String]?
    var updatedBy: String?
    var updatedAt: String?
}

func decodeRecord(_ json: String) -> CloudHouseRecord? {
    guard let data = json.data(using: .utf8) else { return nil }
    return try? JSONDecoder().decode(CloudHouseRecord.self, from: data)
}

// 完整字段
let full = decodeRecord(#"{"roomKey":"1-2334上","roomNo":"2334上","tower":1,"landlord":"康","price":1100,"mediaNames":["a.jpg"]}"#)
expect(full?.roomKey == "1-2334上" && full?.landlord == "康" && full?.price == 1100, "5.1 完整字段解析")
expect(full?.mediaNames == ["a.jpg"], "5.2 mediaNames 解析")

// 缺可选字段（旧版本/部分写入）→ 不应 nil
let partial = decodeRecord(#"{"roomKey":"1-2059","roomNo":"2059"}"#)
expect(partial != nil, "5.3 缺可选字段仍可解析")
expect(partial?.landlord == nil, "5.4 缺字段为 nil（App 侧有默认兜底）")

// 完全错误 JSON → 应失败（App 侧报「账本解析失败」，不静默跳过）
let bad = decodeRecord("not json at all")
expect(bad == nil, "5.5 非法 JSON 解析失败（交由上层报错）")

// ============================================================================
// 6. 同步重试标志（v1.83 syncCloudHouses(retriedOnce:) 防递归套娃的等价逻辑）
//    第一次失败 → 重试；第二次失败 → 不再递归
// ============================================================================
func shouldRetry(_ retriedOnce: Bool) -> Bool { !retriedOnce }
expect(shouldRetry(false) == true, "6.1 首次失败应重试")
expect(shouldRetry(true) == false, "6.2 已重试一次不再递归")

// ============================================================================
// 7. 剪贴板裸房号可选后缀（v2.59 闪退回归）
//    崩溃日志：Range {9223372036854775807, 0}，即 NSNotFound 被直接拿去 substring。
//    NSRegularExpression 的可选捕获组未参与匹配时返回 {NSNotFound, 0}，必须先判空。
// ============================================================================
func bareRoomSuffix(_ text: String) -> String {
    let pattern = "(?:^|[\\s,，。；;、])([0-9]{3,4})\\s*(一层|二层|上层|下层|上|下)?"
    guard let re = try? NSRegularExpression(pattern: pattern) else { return "" }
    let ns = text as NSString
    guard let m = re.firstMatch(in: text, range: NSRange(location: 0, length: ns.length)) else { return "" }
    let r = m.numberOfRanges > 2 ? m.range(at: 2) : NSRange(location: NSNotFound, length: 0)
    return r.location == NSNotFound ? "" : ns.substring(with: r)
}

expect(bareRoomSuffix("2101 900 康") == "", "7.1 可选后缀未命中返回空串、不崩溃")
expect(bareRoomSuffix("2101下 900 康") == "下", "7.2 下层后缀正常识别")
expect(bareRoomSuffix("2101上层 900 康") == "上层", "7.3 上层后缀正常识别")

// ============================================================================
// 8. v2.60 上传日志文案（HouseMediaLogFormat 等价实现）
//    目标：一次新增房源失败只写一条「新增房源」；重试成功只写一条最终成功。
// ============================================================================
func testMediaSummary(images: Int, videos: Int) -> String {
    var parts: [String] = []
    if images > 0 { parts.append("图片\(images)个") }
    if videos > 0 { parts.append("视频\(videos)个") }
    return parts.joined(separator: "，")
}

func testFailureReason(_ raw: String) -> String {
    var text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    for prefix in ["上传失败：", "上传失败:", "错误：", "错误:"] {
        if text.hasPrefix(prefix) {
            text.removeFirst(prefix.count)
            break
        }
    }
    if text.contains("转码") { return "视频转码失败" }
    if text.contains("网络") { return "网络不可用" }
    if text.contains("文件不存在") { return "本地文件不存在" }
    return text.isEmpty ? "媒体上传失败" : text
}

func testFailureDetail(images: Int, videos: Int, error: String) -> String {
    let counts = testMediaSummary(images: images, videos: videos)
    let reason = testFailureReason(error)
    let reasonText = reason.hasPrefix("因") ? reason : "因\(reason)"
    return (counts.isEmpty ? "" : "\(counts)，") + "错误原因：\(reasonText)，已挂任务中心，等待重试"
}

func testRetryDetail(fileCount: Int, ledgerWritten: Bool) -> String {
    "\(max(0, fileCount))个媒体补传成功" + (ledgerWritten ? "，云端账本已写入" : "")
}

expect(testFailureDetail(images: 5, videos: 1, error: "上传失败：视频转码 MP4 失败，已取消上传")
       == "图片5个，视频1个，错误原因：因视频转码失败，已挂任务中心，等待重试",
       "8.1 新增房源失败日志：数量+原因+已挂任务中心")
expect(!testFailureDetail(images: 5, videos: 1, error: "上传失败：视频转码 MP4 失败，已取消上传").contains("成功 5 失败 1"),
       "8.2 失败日志不再写「成功 5 失败 1」冗余统计")
expect(!testFailureDetail(images: 5, videos: 1, error: "上传失败：视频转码 MP4 失败，已取消上传").contains(".MOV"),
       "8.3 失败日志不列文件名")
expect(testFailureReason("网络不可用，已挂到任务中心") == "网络不可用",
       "8.4 断网原因归一化")
expect(testRetryDetail(fileCount: 6, ledgerWritten: true) == "6个媒体补传成功，云端账本已写入",
       "8.5 重试成功日志：补传数量+账本已写入")
expect(testRetryDetail(fileCount: 6, ledgerWritten: false) == "6个媒体补传成功",
       "8.6 账本未写时不误报「已写入」")
expect(testMediaSummary(images: 5, videos: 1) == "图片5个，视频1个",
       "8.7 媒体数量摘要不带文件名")

// ============================================================================
// 9. 收租计划口径（Property.sortedRentRecords / earliestUnpaidRentRecord /
//    outstandingRecords / isPaidForCard 等价实现）
//    规则：应收期只认 monthlyRentRecords 计划内的记录，计划未覆盖的月份不虚构欠租；
//    卡片状态与未收租提醒都从计划取最早一条未交记录。
// ============================================================================
struct TestRecord: Equatable { let year: Int; let month: Int; let isPaid: Bool }

func sortedRecords(_ records: [TestRecord]) -> [TestRecord] {
    records.sorted { $0.year != $1.year ? $0.year < $1.year : $0.month < $1.month }
}
func earliestUnpaid(_ records: [TestRecord]) -> TestRecord? {
    sortedRecords(records).first { !$0.isPaid }
}
func outstanding(_ records: [TestRecord], upTo y: Int, _ m: Int) -> [TestRecord] {
    sortedRecords(records).filter { !$0.isPaid && ($0.year < y || ($0.year == y && $0.month <= m)) }
}
/// nextDueDays：下一未交期距今天数（由应收日真实日期差算出，这里直接喂入等价结果）
func cardPaid(_ records: [TestRecord], nowY: Int, nowM: Int, nextDueDays: Int) -> Bool {
    let sorted = sortedRecords(records)
    guard !sorted.isEmpty else { return false }
    if !outstanding(sorted, upTo: nowY, nowM).isEmpty { return false }
    let hasUpToNow = sorted.contains { $0.year < nowY || ($0.year == nowY && $0.month <= nowM) }
    if !hasUpToNow { return sorted.first!.isPaid }
    guard earliestUnpaid(sorted) != nil else { return true }
    return nextDueDays > 3
}

// 本案：今天 2026-11-22，首期 2026-12 已勾，2027-01 起未勾
let caseA: [TestRecord] = [
    TestRecord(year: 2026, month: 12, isPaid: true),
    TestRecord(year: 2027, month: 1, isPaid: false),
    TestRecord(year: 2027, month: 2, isPaid: false),
]
expect(earliestUnpaid(caseA) == TestRecord(year: 2027, month: 1, isPaid: false), "9.1 最早未交期取计划内 2027-01")
expect(outstanding(caseA, upTo: 2026, 11).isEmpty, "9.2 首期之前（2026-11）不计入欠租，不虚构逾期")
expect(cardPaid(caseA, nowY: 2026, nowM: 11, nextDueDays: 40) == true, "9.3 首期已交、下期尚远 → 卡片已收")

// 首期未交、计划还没到当前月
let caseB: [TestRecord] = [TestRecord(year: 2026, month: 12, isPaid: false)]
expect(cardPaid(caseB, nowY: 2026, nowM: 11, nextDueDays: 9) == false, "9.4 首期未交且未到当前月 → 待收")
expect(earliestUnpaid(caseB)?.year == 2026 && earliestUnpaid(caseB)?.month == 12, "9.5 提醒应收期是首期 12 月，不是 11 月")

// 当月有未交记录
let caseC: [TestRecord] = [TestRecord(year: 2026, month: 11, isPaid: false)]
expect(cardPaid(caseC, nowY: 2026, nowM: 11, nextDueDays: 2) == false, "9.6 当月未交 → 待收")

// 全部收齐
let caseD: [TestRecord] = [
    TestRecord(year: 2026, month: 11, isPaid: true),
    TestRecord(year: 2026, month: 12, isPaid: true),
]
expect(earliestUnpaid(caseD) == nil, "9.7 全部已交 → 无未交记录，不进提醒")
expect(cardPaid(caseD, nowY: 2026, nowM: 11, nextDueDays: 0) == true, "9.8 全部收齐 → 卡片已收")

// AI 欠租清单：只列计划内存在且未交的月份；计划外的 2026-11 不算
let caseE: [TestRecord] = [
    TestRecord(year: 2026, month: 10, isPaid: false),
    TestRecord(year: 2026, month: 12, isPaid: false),
]
let listed = outstanding(caseE, upTo: 2026, 11)
expect(listed == [TestRecord(year: 2026, month: 10, isPaid: false)], "9.9 欠租清单只统计计划内的 2026-10，漏列计划外 11 月")

// ============================================================================
// 10. 包租付租期次统一口径（PayoutSchedule 等价实现，b102 小组件排序修复）
//     规则：真实付款月按「起租月 + 期序×每期月数」滚动（季付不固定 3/6/9/12）；
//     monthlyPayouts.month 是内部期编号（季付 3/6/9/12…），不是真实自然月；
//     旧版误写的错月记录（如季付合同出现 month=10）是孤儿，不参与期数/排序。
//     以下全部为虚构数据。
// ============================================================================
struct CorePayoutRecord {
    let method: String
    let start: Date
    let dueDay: Int
    let monthlyRent: Double
    let freeDays: Int
    let paidMonths: Set<Int>
    let amounts: [Int: Double]
    let orphanMonths: [Int]
}

struct CorePeriod: Equatable {
    let index: Int
    let recordMonth: Int
    let displayMonth: Int
    let due: Date
    let amount: Double
    let paid: Bool
    let overdue: Bool
    let daysDiff: Int
}

enum CoreSchedule {
    static func periodMonths(_ m: String) -> Int { m == "季付" ? 3 : (m == "半年付" ? 6 : (m == "年付" ? 12 : 1)) }
    static func periodCount(_ m: String) -> Int { m == "季付" ? 4 : (m == "半年付" ? 2 : (m == "年付" ? 1 : 12)) }
    static func recordMonth(_ m: String, _ i: Int) -> Int { (i + 1) * periodMonths(m) }
    static func legalMonths(_ m: String) -> Set<Int> { Set((0..<periodCount(m)).map { recordMonth(m, $0) }) }
    static func displayMonth(startMonth sm: Int, index i: Int, pm: Int) -> Int { ((sm - 1 + i * pm) % 12) + 1 }

    static func dueDate(start: Date, dueDay: Int, index i: Int, pm: Int, cal: Calendar) -> Date {
        let c = cal.dateComponents([.year, .month, .day], from: start)
        let sy = c.year!, sm = c.month!, sd = c.day!
        let month = displayMonth(startMonth: sm, index: i, pm: pm)
        let year = sy + (sm - 1 + i * pm) / 12
        let monthStart = cal.date(from: DateComponents(year: year, month: month, day: 1))!
        let maxDay = cal.range(of: .day, in: .month, for: monthStart)!.count
        let day = min(max(1, dueDay > 0 ? dueDay : sd), maxDay)
        return cal.date(from: DateComponents(year: year, month: month, day: day))!
    }

    static func plannedAmount(rent: Double, freeDays: Int, method: String, index i: Int) -> Double {
        let count = periodCount(method), pm = 12 / count
        let totalDays = pm * 30, daily = rent / 30.0
        var rem = freeDays
        for k in 0..<count {
            let free = min(rem, totalDays)
            if k == i { return daily * Double(totalDays - free) }
            rem -= free
        }
        return 0
    }

    static func periods(_ r: CorePayoutRecord, now: Date, cal: Calendar) -> [CorePeriod] {
        let count = periodCount(r.method), pm = periodMonths(r.method)
        let sm = cal.component(.month, from: r.start)
        return (0..<count).map { i in
            let rm = recordMonth(r.method, i)
            let paid = r.paidMonths.contains(rm)
            let due = dueDate(start: r.start, dueDay: r.dueDay, index: i, pm: pm, cal: cal)
            let amount = (r.amounts[rm] ?? 0) > 0
                ? r.amounts[rm]!
                : plannedAmount(rent: r.monthlyRent, freeDays: r.freeDays, method: r.method, index: i)
            let overdue = due < now
            let daysDiff = abs(cal.dateComponents([.day], from: now, to: due).day ?? 0)
            return CorePeriod(index: i, recordMonth: rm,
                              displayMonth: displayMonth(startMonth: sm, index: i, pm: pm),
                              due: due, amount: amount, paid: paid,
                              overdue: overdue, daysDiff: daysDiff)
        }
    }

    static func nextUnpaid(_ r: CorePayoutRecord, now: Date, cal: Calendar) -> CorePeriod? {
        periods(r, now: now, cal: cal).first { !$0.paid }
    }

    static func orphanMonths(in r: CorePayoutRecord) -> [Int] {
        let legal = legalMonths(r.method)
        return r.orphanMonths.filter { !legal.contains($0) }.sorted()
    }

    static func urgencySorted(_ items: [CorePeriod]) -> [CorePeriod] {
        items.sorted { a, b in
            if a.overdue != b.overdue { return a.overdue && !b.overdue }
            if a.overdue && b.overdue { return a.daysDiff > b.daysDiff }
            return a.daysDiff < b.daysDiff
        }
    }
}

var coreCal = Calendar(identifier: .gregorian)
coreCal.timeZone = TimeZone(identifier: "UTC")!
func coreDate(_ y: Int, _ m: Int, _ d: Int) -> Date {
    coreCal.date(from: DateComponents(year: y, month: m, day: d))!
}
func ymd(_ d: Date) -> (Int, Int, Int) {
    let c = coreCal.dateComponents([.year, .month, .day], from: d)
    return (c.year!, c.month!, c.day!)
}
func makePayout(method: String = "季付", start: Date, dueDay: Int = 1, rent: Double = 1000,
                free: Int = 45, paid: Set<Int> = [], amounts: [Int: Double] = [:],
                orphans: [Int] = []) -> CorePayoutRecord {
    CorePayoutRecord(method: method, start: start, dueDay: dueDay, monthlyRent: rent,
                     freeDays: free, paidMonths: paid, amounts: amounts, orphanMonths: orphans)
}
let coreNow = coreDate(2027, 1, 1)

// 10.1 内部期编号集合
expect(CoreSchedule.legalMonths("季付") == [3, 6, 9, 12], "10.1a 季付内部编号 3/6/9/12")
expect(CoreSchedule.legalMonths("半年付") == [6, 12], "10.1b 半年付内部编号 6/12")
expect(CoreSchedule.legalMonths("年付") == [12], "10.1c 年付内部编号 12")
expect(CoreSchedule.legalMonths("月付") == Set(1...12), "10.1d 月付内部编号 1..12")

// 10.2 孤儿记录识别：季付合同出现 month=10 即异常，合法 month=6 不算
let orphanCase = makePayout(start: coreDate(2026, 7, 1), paid: [3, 6], orphans: [10])
expect(CoreSchedule.orphanMonths(in: orphanCase) == [10], "10.2 季付 month=10 识别为孤儿")
expect(CoreSchedule.orphanMonths(in: makePayout(start: coreDate(2026, 7, 1), paid: [3, 6])).isEmpty,
       "10.2b 正常记录无孤儿")

// 10.3 7 月起租季付：真实付款日滚动 7/1、10/1、次年 1/1、4/1（不是固定 3/6/9/12）
let julQuarter = makePayout(start: coreDate(2026, 7, 1))
let julDates = CoreSchedule.periods(julQuarter, now: coreNow, cal: coreCal).map { ymd($0.due) }
expect(julDates == [(2026, 7, 1), (2026, 10, 1), (2027, 1, 1), (2027, 4, 1)],
       "10.3 7月起租季付付款日按起租月滚动并精确跨年")

// 10.4 2 月起租季付：2/5/8/11
let febQuarter = makePayout(start: coreDate(2026, 2, 1))
let febDates = CoreSchedule.periods(febQuarter, now: coreNow, cal: coreCal).map { ymd($0.due) }
expect(febDates == [(2026, 2, 1), (2026, 5, 1), (2026, 8, 1), (2026, 11, 1)],
       "10.4 2月起租季付付款月为 2/5/8/11")

// 10.5 月付 5/10 起租，第 9 期（i=8）落到次年 1/10，内部编号 9
let mayMonthly = makePayout(method: "月付", start: coreDate(2026, 5, 10), dueDay: 10, free: 45,
                           paid: Set(1...8))
if let p9 = CoreSchedule.nextUnpaid(mayMonthly, now: coreNow, cal: coreCal) {
    expect(ymd(p9.due) == (2027, 1, 10) && p9.displayMonth == 1 && p9.recordMonth == 9,
           "10.5 月付5/10起租第9期=2027-01-10（内部编号9）")
} else {
    expect(false, "10.5 应存在第9期未付")
}

// 10.6 免租期 45 天摊抵：首期 1500，之后每期 3000（月租 1000、季付）
let julAmounts = CoreSchedule.periods(julQuarter, now: coreNow, cal: coreCal).map { $0.amount }
expect(zip(julAmounts, [1500.0, 3000.0, 3000.0, 3000.0]).allSatisfy { abs($0 - $1) < 0.01 },
       "10.6 免租45天摊抵金额 1500/3000/3000/3000")

// 10.7 金额优先取实际登记（>0），否则才用计划金额
let recorded = makePayout(start: coreDate(2026, 7, 1), paid: [3], amounts: [6: 3050])
if let p = CoreSchedule.nextUnpaid(recorded, now: coreNow, cal: coreCal) {
    expect(p.recordMonth == 6 && abs(p.amount - 3050) < 0.01, "10.7 未付期有登记金额时优先 3050")
} else {
    expect(false, "10.7 应找到第2期")
}

// 10.8 回归主用例：已付合法期 3、6，另有 month=10 孤儿；下期必须是 2027-01-01（编号9/3000），
//     不能把孤儿当成第 3 笔已付而错推到 2027-04-01
let bugCase = makePayout(start: coreDate(2026, 7, 1), paid: [3, 6], orphans: [10])
if let next = CoreSchedule.nextUnpaid(bugCase, now: coreNow, cal: coreCal) {
    expect(next.recordMonth == 9 && ymd(next.due) == (2027, 1, 1) && abs(next.amount - 3000) < 0.01,
           "10.8 孤儿 month=10 不影响下期：仍为 2027-01-01 / 编号9 / 3000")
} else {
    expect(false, "10.8 应存在未付期")
}

// 10.9 交租日 31 号在 2 月收敛到月末（2027 平年 28 天）
let endMonth = makePayout(method: "月付", start: coreDate(2026, 12, 31), dueDay: 31, free: 0)
let endDates = CoreSchedule.periods(endMonth, now: coreNow, cal: coreCal).prefix(3).map { ymd($0.due) }
expect(Array(endDates) == [(2026, 12, 31), (2027, 1, 31), (2027, 2, 28)],
       "10.9 31号交租在2月收敛到28号且不漂移")

// 10.10 逾期优先：12/1（逾期31天）> 12/20（逾期12天）> 1/10（未来9天）
let overdueA = makePayout(method: "月付", start: coreDate(2026, 9, 1), dueDay: 1, free: 0, paid: [1, 2, 3])
let overdueC = makePayout(method: "月付", start: coreDate(2026, 8, 20), dueDay: 20, free: 0, paid: [1, 2, 3, 4])
let futureB = makePayout(method: "月付", start: coreDate(2026, 5, 10), dueDay: 10, free: 45, paid: Set(1...8))
let picked = CoreSchedule.urgencySorted([
    CoreSchedule.nextUnpaid(futureB, now: coreNow, cal: coreCal)!,
    CoreSchedule.nextUnpaid(overdueA, now: coreNow, cal: coreCal)!,
    CoreSchedule.nextUnpaid(overdueC, now: coreNow, cal: coreCal)!,
]).map { ymd($0.due) }
expect(picked == [(2026, 12, 1), (2026, 12, 20), (2027, 1, 10)],
       "10.10 逾期优先且逾期越久越靠前，未逾期按临近排序")

// 10.11 全部合法期付清 → 无下期
let allPaid = makePayout(start: coreDate(2026, 7, 1), paid: [3, 6, 9, 12])
expect(CoreSchedule.nextUnpaid(allPaid, now: coreNow, cal: coreCal) == nil, "10.11 四期付清后无下期")

// ============================================================================
// 汇总
// ============================================================================
if failed == 0 {
    print("✅ ALL PASSED（\(passed) 项）——核心逻辑全部正确")
} else {
    print("❌ \(failed) 项失败 / \(passed) 项通过")
    exit(1)
}
