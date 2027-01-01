import Foundation
import SwiftData

@Model
final class PayoutRecord {
    var id: UUID
    var roomNumber: String
    var manager: String
    var unitType: String
    var leaseStartDate: Date
    var leaseEndDate: Date
    var leaseDuration: String
    var rentFreeDays: Int // 免租期（天）
    var monthlyRent: Double? // 月租金（可选，兼容旧数据）
    var annualRent: Double // 年租金（=月租金*12，自动计算）
    var deposit: Double
    var waterMeterBase: Int
    var electricMeterBase: Int
    var rentDueDay: Int // 付款日 1-31
    var paymentMethod: String // 月付, 季付, 半年付, 年付
    var monthlyPayouts: [PayoutMonthRecord]
    var monthlyUtilityRecords: [PayoutUtilityRecord]
    var notes: String
    var isDeleted: Bool = false
    var deletedAt: Date? = nil

    init(id: UUID = UUID(), roomNumber: String = "", manager: String = "", unitType: String = "",
         leaseStartDate: Date = Date(), leaseEndDate: Date = Date(),
         leaseDuration: String = "", rentFreeDays: Int = 0, monthlyRent: Double? = nil,
         annualRent: Double = 0,
         deposit: Double = 0, waterMeterBase: Int = 0, electricMeterBase: Int = 0,
         rentDueDay: Int = 1, paymentMethod: String = "月付",
         notes: String = "") {
        self.id = id
        self.roomNumber = roomNumber
        self.manager = manager
        self.unitType = unitType
        self.leaseStartDate = leaseStartDate
        self.leaseEndDate = leaseEndDate
        self.leaseDuration = leaseDuration
        self.rentFreeDays = rentFreeDays
        self.monthlyRent = monthlyRent
        self.annualRent = annualRent
        self.deposit = deposit
        self.waterMeterBase = waterMeterBase
        self.electricMeterBase = electricMeterBase
        self.rentDueDay = rentDueDay
        self.paymentMethod = paymentMethod
        self.monthlyPayouts = []
        self.monthlyUtilityRecords = []
        self.notes = notes
    }
}

@Model
final class PayoutMonthRecord {
    var id: UUID
    var month: Int
    var amount: Double
    var isPaid: Bool
    var paidDate: Date?

    init(id: UUID = UUID(), month: Int, amount: Double = 0, isPaid: Bool = false) {
        self.id = id
        self.month = month
        self.amount = amount
        self.isPaid = isPaid
        self.paidDate = nil
    }
}

@Model
final class PayoutUtilityRecord {
    var id: UUID
    var date: Date // 结算日期
    var waterAmount: Double
    var electricAmount: Double
    var isSettled: Bool

    init(id: UUID = UUID(), date: Date = Date(), waterAmount: Double = 0, electricAmount: Double = 0, isSettled: Bool = false) {
        self.id = id
        self.date = date
        self.waterAmount = waterAmount
        self.electricAmount = electricAmount
        self.isSettled = isSettled
    }
}

// v2.19：付租计划金额（与包租板块付租计划同口径，含免租期按天扣减）。
// 工作台提醒、付租计划展示统一走这里，避免“月租×期数月”与实际应付不一致。
extension PayoutRecord {
    var planPeriodCount: Int {
        PayoutSchedule.periodCount(for: paymentMethod)
    }

    /// 第 index 期（0 起）应付金额：月租按 30 天折算，免租期从第一期起逐期扣减。
    func plannedAmount(forPeriodIndex index: Int) -> Double {
        let periodCount = planPeriodCount
        let periodMonths = 12 / periodCount
        let monthlyRent = (monthlyRent ?? 0) > 0 ? (monthlyRent ?? 0) : annualRent / 12.0
        let dailyRent = monthlyRent / 30.0
        var remainingFreeDays = max(rentFreeDays, 0)
        var amount = monthlyRent * Double(periodMonths)

        for _ in 0...max(index, 0) {
            let totalDays = periodMonths * 30
            let freeDays = min(remainingFreeDays, totalDays)
            amount = dailyRent * Double(totalDays - freeDays)
            remainingFreeDays -= freeDays
        }
        return amount
    }
}

// MARK: - 包租付租期次统一计算（小组件 / 包租列表 / 工作台共用，口径唯一）
//
// 关键口径（b102 修复小组件排序错误）：
// 1. 真实付款日期按「起租月 + 期序 × 每期月数」滚动——季付不固定在 3/6/9/12 月，
//    例如 7 月起租的季付合同付款月为 7/10/1/4；年份用整除公式精确跨年。
// 2. PayoutMonthRecord.month 存的是「内部期编号」：第 i 期 = (i+1)×每期月数
//    （季付 3/6/9/12、半年付 6/12、年付 12、月付 1..12），不是真实自然月；
//    匹配付款记录时一律用 recordMonth(for:index:)，不能拿真实月份直接匹配。
// 3. 旧版快捷付租曾按真实自然月写入（如季付合同出现 month=10），这类记录是孤儿，
//    不属于任何一期，统计/排序必须忽略，并可在详情页清理。
struct PayoutPeriod: Equatable {
    let index: Int
    /// 内部期编号（匹配 PayoutMonthRecord.month）
    let recordMonth: Int
    /// 真实付款月份（按起租月滚动，1-12）
    let displayMonth: Int
    /// 真实付款日（已处理跨年与 31 号月末收敛）
    let dueDate: Date
    /// 应付金额：优先实际登记金额（>0），否则取计划金额（含免租摊抵）
    let amount: Double
    let isPaid: Bool
    let isOverdue: Bool
    /// 与今天相差的绝对天数
    let daysDiff: Int
}

enum PayoutSchedule {
    /// 每期相隔的自然月数：月付 1 / 季付 3 / 半年付 6 / 年付 12
    static func periodMonths(for method: String) -> Int {
        switch method {
        case "季付": return 3
        case "半年付": return 6
        case "年付": return 12
        default: return 1
        }
    }

    /// 一年的计划期数：月付 12 / 季付 4 / 半年付 2 / 年付 1
    static func periodCount(for method: String) -> Int {
        switch method {
        case "季付": return 4
        case "半年付": return 2
        case "年付": return 1
        default: return 12
        }
    }

    /// 内部期编号（写入 PayoutMonthRecord.month 的值）
    static func recordMonth(for method: String, index: Int) -> Int {
        (index + 1) * periodMonths(for: method)
    }

    /// 该付款方式下全部合法内部期编号（识别旧版误写的孤儿记录）
    static func legalRecordMonths(for method: String) -> Set<Int> {
        let count = periodCount(for: method)
        return Set((0..<count).map { recordMonth(for: method, index: $0) })
    }

    /// 真实付款月份（1-12），按起租月滚动并回绕
    static func displayMonth(startMonth: Int, index: Int, periodMonths pm: Int) -> Int {
        ((startMonth - 1 + index * pm) % 12) + 1
    }

    /// 真实付款日：月份按起租月滚动，年份整除精确跨年，交租日 31 号收敛到当月最后一天
    static func dueDate(start: Date, dueDay: Int, index: Int, periodMonths pm: Int,
                        calendar: Calendar = .current) -> Date {
        let comps = calendar.dateComponents([.year, .month, .day], from: start)
        let startYear = comps.year ?? calendar.component(.year, from: start)
        let startMonth = comps.month ?? 1
        let startDay = comps.day ?? 1
        let offsetMonths = index * pm
        let month = displayMonth(startMonth: startMonth, index: index, periodMonths: pm)
        let year = startYear + (startMonth - 1 + offsetMonths) / 12
        let monthStart = calendar.date(from: DateComponents(year: year, month: month, day: 1)) ?? start
        let maxDay = calendar.range(of: .day, in: .month, for: monthStart)?.count ?? 28
        let wantedDay = dueDay > 0 ? dueDay : startDay
        let day = max(1, min(wantedDay, maxDay))
        return calendar.date(from: DateComponents(year: year, month: month, day: day)) ?? start
    }

    /// 某份包租合同的全部计划期（按期序排列，含已付/未付、金额、逾期标记）
    static func periods(for payout: PayoutRecord, now: Date = Date(),
                        calendar: Calendar = .current) -> [PayoutPeriod] {
        let method = payout.paymentMethod
        let count = periodCount(for: method)
        let pm = periodMonths(for: method)
        let start = payout.leaseStartDate
        let startMonth = calendar.component(.month, from: start)
        let dueDay = payout.rentDueDay > 0 ? payout.rentDueDay : calendar.component(.day, from: start)

        return (0..<count).map { i in
            let rm = recordMonth(for: method, index: i)
            let record = payout.monthlyPayouts.first { $0.month == rm }
            let isPaid = record?.isPaid ?? false
            let amount: Double
            if let record = record, record.amount > 0 {
                amount = record.amount
            } else {
                amount = payout.plannedAmount(forPeriodIndex: i)
            }
            let due = dueDate(start: start, dueDay: dueDay, index: i, periodMonths: pm, calendar: calendar)
            let isOverdue = due < now
            let daysDiff = abs(calendar.dateComponents([.day], from: now, to: due).day ?? 0)
            return PayoutPeriod(
                index: i,
                recordMonth: rm,
                displayMonth: displayMonth(startMonth: startMonth, index: i, periodMonths: pm),
                dueDate: due,
                amount: amount,
                isPaid: isPaid,
                isOverdue: isOverdue,
                daysDiff: daysDiff
            )
        }
    }

    /// 第一条未付期（按计划期序）；全部付清返回 nil
    static func nextUnpaid(for payout: PayoutRecord, now: Date = Date(),
                           calendar: Calendar = .current) -> PayoutPeriod? {
        periods(for: payout, now: now, calendar: calendar).first { !$0.isPaid }
    }

    /// 跨合同排序：逾期优先（逾期越久越靠前），未逾期按距今天数升序。
    /// 与工作台包租提醒、包租列表排序保持一致。
    static func urgencySort<T>(_ items: [T], period: (T) -> PayoutPeriod) -> [T] {
        items.sorted { a, b in
            let pa = period(a)
            let pb = period(b)
            if pa.isOverdue != pb.isOverdue { return pa.isOverdue && !pb.isOverdue }
            if pa.isOverdue && pb.isOverdue { return pa.daysDiff > pb.daysDiff }
            return pa.daysDiff < pb.daysDiff
        }
    }

    /// 无法对应到该付款方式任何一期的付款记录（旧版按自然月误写的孤儿记录）
    static func orphanRecords(in payout: PayoutRecord) -> [PayoutMonthRecord] {
        let legal = legalRecordMonths(for: payout.paymentMethod)
        return payout.monthlyPayouts
            .filter { !legal.contains($0.month) }
            .sorted { ($0.paidDate ?? .distantPast) < ($1.paidDate ?? .distantPast) }
    }
}
