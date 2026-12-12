//
//  MeterSettingsDetailView.swift
//  公寓管家 · 电表监控设置
//  查询链接自定义更换（换微信换链接）/ 数据源方案 / 低电量阈值 / 定时刷新 / 提醒
//

import SwiftUI
import UIKit

struct MeterSettingsDetailView: View {
    @EnvironmentObject private var store: MeterStore
    @Environment(\.dismiss) private var dismiss

    @State private var linkInput = ""
    @State private var linkTip: String?
    @State private var showLinkSaved = false

    var body: some View {
        Form {
            Section {
                VStack(alignment: .leading, spacing: 8) {
                    Text("官方电表查询链接")
                        .font(.system(size: 13))
                        .foregroundColor(.themeText3)
                    TextField("粘贴微信里的查询链接", text: $linkInput, axis: .vertical)
                        .lineLimit(3...5)
                        .font(.system(size: 14))
                        .padding(10)
                        .background(Color.themeBorder.opacity(0.3))
                        .clipShape(RoundedRectangle(cornerRadius: 10))
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    Button {
                        saveLink()
                    } label: {
                        Text("保存链接")
                            .font(.system(size: 14, weight: .bold))
                            .foregroundColor(.white)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 11)
                            .background(Color.themeAccentDark)
                            .clipShape(RoundedRectangle(cornerRadius: 10))
                    }
                    if !store.settings.openId.isEmpty {
                        Label("当前微信身份：\(maskedOpenId)", systemImage: "checkmark.circle.fill")
                            .font(.system(size: 12))
                            .foregroundColor(.themeAccentDark)
                    }
                    if let tip = linkTip {
                        Text(tip)
                            .font(.system(size: 12))
                            .foregroundColor(tip.contains("已保存") ? .themeAccentDark : .red)
                    }
                }
            } header: {
                Text("查询链接")
            } footer: {
                Text("从微信复制电表缴费页链接粘贴到这里，App 会解析 openId 作为查询身份。换微信后需更换链接（openId 随微信账号变化）。链接默认仅保存在本机；若开启下方「云端轮询」，查询链接与 openId、电表清单会同步到你自己配置的服务器，用于服务器云端定时轮询（频率可在下方自行设置）；查出来的告警是否推送到手机，由「设置 → 远程推送」里的电表 BARK / 微信 / 企微开关控制。")
            }

            Section {
                Picker("数据源方案", selection: Binding(
                    get: { store.settings.provider },
                    set: { store.settings.provider = $0; store.saveSettings() }
                )) {
                    ForEach(MeterProviderKind.allCases, id: \.self) { kind in
                        Text(kind.label).tag(kind)
                    }
                }
                .pickerStyle(.navigationLink)
            } header: {
                Text("数据源")
            } footer: {
                Text("直连接口：无需打开网页，串行查询更快更稳（默认）。网页抓取：通过隐藏网页读取数据，作为官方改版时的兜底。")
            }

            Section {
                HStack {
                    Text("低电量阈值")
                    Spacer()
                    HStack(spacing: 2) {
                        TextField("30", value: Binding(
                            get: { store.settings.lowThreshold },
                            set: { store.settings.lowThreshold = max(1, min(999, $0)); store.saveSettings() }
                        ), format: .number)
                            .keyboardType(.decimalPad)
                            .multilineTextAlignment(.trailing)
                            .frame(width: 56)
                        Text("度")
                            .font(.system(size: 13))
                            .foregroundColor(.themeText3)
                    }
                }
            } header: {
                Text("预警")
            } footer: {
                Text("刷新后剩余电量低于阈值的房号在列表标红，拉闸房号同样标红。低电量/拉闸告警由服务器云端轮询按通道推送（在「设置 → 远程推送 → 电表推送」的 BARK / 微信 / 企微开关）；App 无法常驻后台，不再使用本机本地通知，避免漏报和重复弹。")
            }

            Section {
                Toggle("定时自动刷新", isOn: Binding(
                    get: { store.settings.autoRefreshEnabled },
                    set: { store.settings.autoRefreshEnabled = $0; store.saveSettings() }
                ))
                if store.settings.autoRefreshEnabled {
                    Picker("刷新间隔", selection: Binding(
                        get: { store.settings.autoRefreshMinutes },
                        set: { store.settings.autoRefreshMinutes = $0; store.saveSettings() }
                    )) {
                        Text("10 分钟").tag(10)
                        Text("30 分钟").tag(30)
                        Text("1 小时").tag(60)
                        Text("2 小时").tag(120)
                    }
                    .pickerStyle(.menu)
                }
            } header: {
                Text("自动刷新")
            } footer: {
                Text("开启后只在 App 运行期间按间隔自动刷新全部电表；关闭后只有手动点「刷新」才更新（进入电表板块不会自动刷新）。")
            }

            MeterCloudWatchSection()
        }
        .navigationTitle("电表监控设置")
        .navigationBarTitleDisplayMode(.inline)
        .onAppear {
            linkInput = store.settings.queryLink
        }
    }

    private var maskedOpenId: String {
        let id = store.settings.openId
        guard id.count > 8 else { return id }
        return String(id.prefix(4)) + "****" + String(id.suffix(4))
    }

    private func saveLink() {
        let trimmed = linkInput.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            linkTip = "请先粘贴查询链接"
            return
        }
        guard let openId = store.parseOpenId(from: trimmed), !openId.isEmpty else {
            linkTip = "链接里没有找到 openId，请粘贴完整的电表缴费页链接（形如 http://wy.mlh-china.com/electricmeter/?openId=…）"
            return
        }
        store.applyQueryLink(trimmed)
        store.resetSession()
        linkTip = "已保存，当前微信身份 openId 已更新"
    }
}

// MARK: - 云端值守区（#235：仅在现有电表设置页底部新增，不改动上方原有项目）

private struct MeterCloudWatchSection: View {
    @EnvironmentObject private var store: MeterStore

    @State private var tip: String?
    @State private var busy = false
    @State private var tokenSaved = false
    @State private var pollTag: Int = 1          // 云端轮询间隔：1–12 小时
    @State private var pollMode: String = "interval" // interval / fixed
    @State private var fixedPollTime = Date()     // 每天固定轮询时间
    @State private var runningNow = false         // 「立即轮询一次」请求中

    @MainActor
    private var sync: MeterCloudSync { MeterCloudSync.shared }
    private var tipPositive: Bool {
        guard let t = tip else { return false }
        return t.contains("成功") || t.contains("已发送") || t.contains("已保存") || t.contains("已连接")
    }

    var body: some View {
        Section {
            Toggle(isOn: Binding(
                get: { store.settings.cloudWatchEnabled },
                set: { onToggle($0) }
            )) {
                Label("开启云端轮询", systemImage: "cloud.bolt.fill")
                    .font(.system(size: 14))
            }
            .disabled(busy || runningNow)

            pollScheduleBlock

            VStack(alignment: .leading, spacing: 10) {
                    // 服务器地址与授权码只在「设置 → 账号与服务器」维护，这里不再重复输入。
                    if !tokenSaved {
                        Text("尚未接入服务器：请到「设置 → 账号与服务器」填写服务器授权码完成授权，房源台账、电表值守与通知推送共用同一账号。")
                            .font(.system(size: 11))
                            .foregroundColor(.themeText3)
                            .lineLimit(3)
                    }

                    if !store.cloudStatusText.isEmpty {
                        Label(store.cloudStatusText, systemImage: "arrow.triangle.2.circlepath")
                            .font(.system(size: 11))
                            .foregroundColor(.themeText3)
                            .lineLimit(3)
                    }
                    if let tip, !tip.isEmpty {
                        Text(tip)
                            .font(.system(size: 12))
                            .foregroundColor(tipPositive ? .themeAccentDark : .red)
                    }

                    if store.settings.cloudWatchEnabled && tokenSaved {
                        HStack(spacing: 18) {
                            Button {
                                Task { _ = await sync.pushConfig(store: store, enabled: true) }
                            } label: {
                                Label("立即同步配置", systemImage: "arrow.clockwise")
                            }
                            Button {
                                Task { await runNow() }
                            } label: {
                                HStack(spacing: 5) {
                                    if runningNow { ProgressView().controlSize(.small) }
                                    Label("立即轮询一次", systemImage: "bolt.fill")
                                }
                            }
                            .disabled(runningNow)
                            Spacer()
                        }
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundColor(.themeAccentDark)
                    }
                }
                .padding(.vertical, 2)
                .buttonStyle(.borderless)

        } header: {
            Text("云端轮询（测试）")
        } footer: {
            Text("这个开关只决定服务器要不要按间隔或每天固定时间替你查询电表（查询链接/openId、阈值、轮询方式与电表清单会自动同步；开启时进电表首页自动拉取云端快照，关闭后保持纯手动刷新）。查出来的告警要不要推送到手机，统一到「设置 → 远程推送」里控制；服务器授权统一在「设置 → 账号与服务器」里填写。")
        }
        .onAppear {
            tokenSaved = sync.hasToken
            let hours = store.settings.cloudPollMinutes / 60
            pollTag = (1...12).contains(hours) ? hours : 1
            pollMode = store.settings.cloudPollMode
            let t = store.settings.cloudFixedTime
            fixedPollTime = Calendar.current.date(
                bySettingHour: t.hour, minute: t.minute, second: 0, of: Date()) ?? Date()
        }
    }

    // MARK: 云端轮询间隔（租户级，随 config 下发，服务器热生效）

    @ViewBuilder
    private var pollScheduleBlock: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("服务器轮询方式")
                .font(.system(size: 12))
                .foregroundColor(.themeText3)
            Picker("服务器轮询方式", selection: $pollMode) {
                Text("按小时间隔").tag("interval")
                Text("每天固定时间").tag("fixed")
            }
            .pickerStyle(.segmented)
            .onChange(of: pollMode) { _, mode in
                store.settings.cloudPollMode = mode
                store.saveSettings()
            }

            if pollMode == "fixed" {
                DatePicker("每天轮询时间",
                           selection: $fixedPollTime,
                           displayedComponents: .hourAndMinute)
                    .datePickerStyle(.wheel)
                    .labelsHidden()
                    .frame(maxWidth: .infinity)
                    .onChange(of: fixedPollTime) { _, date in
                        let c = Calendar.current.dateComponents([.hour, .minute], from: date)
                        store.settings.setCloudFixedTime(hour: c.hour ?? 8, minute: c.minute ?? 0)
                        store.saveSettings()
                    }
                Text("每天 \(store.settings.cloudFixedTimeText) 轮询一次；选固定时间后不再按小时间隔轮询。")
                    .font(.system(size: 10))
                    .foregroundColor(.themeText3)
                    .frame(maxWidth: .infinity, alignment: .center)
            } else {
                Picker("服务器轮询间隔", selection: $pollTag) {
                    ForEach(1...12, id: \.self) { h in
                        Text("\(h) 小时").tag(h)
                    }
                }
                .pickerStyle(.menu)
                .font(.system(size: 13))
                .onChange(of: pollTag) { _, tag in
                    store.settings.cloudPollMinutes = tag * 60
                    store.saveSettings()   // 防抖全量同步，pollIntervalSeconds 随 config 下发
                }
            }

            Text("两种方式二选一：按小时间隔会在上一轮结束后隔 N 小时再跑；固定时间则每天到点跑一次。保存并同步后服务器下一轮即按新设置调度，无需重启。")
                .font(.system(size: 10))
                .foregroundColor(.themeText3)
        }
        .padding(9)
        .background(Color.themeBorder.opacity(0.18))
        .clipShape(RoundedRectangle(cornerRadius: 9))
    }

    // MARK: 动作

    @MainActor
    private func onToggle(_ on: Bool) {
        if on {
            Task { await turnOn() }
        } else {
            store.settings.cloudWatchEnabled = false
            store.saveSettings() // 钩子防抖补发 enabled=false，服务器停止该租户轮询
        }
    }

    @MainActor
    private func turnOn() async {
        busy = true
        defer { busy = false }
        tip = nil

        guard sync.hasToken else {
            tip = "尚未接入服务器：请到「设置 → 账号与服务器」填写服务器授权码完成授权，再开启云端轮询"
            return
        }
        UserDefaults.standard.set(true, forKey: MeterCloudConfig.wasEnabledKey)
        store.settings.cloudWatchEnabled = true
        store.saveSettings() // 落盘开关并触发防抖全量同步
        tokenSaved = true
        _ = await sync.pushConfig(store: store, enabled: true) // 立即同步一次，不必等防抖
    }

    @MainActor
    private func runNow() async {
        runningNow = true
        defer { runningNow = false }
        let result = await sync.runNow(store: store)
        store.cloudStatusText = result
    }
}

// MARK: - 统一推送通道设置页（notify-hub：账号建档 / 一人多设备 Bark / 模块开关 / 最近投递）

struct NotifyHubSettingsView: View {
    @ObservedObject private var hub = NotifyHub.shared
    @Environment(\.modelContext) private var modelContext

    @State private var usernameInput = ""
    @State private var barkInput = ""
    @State private var deviceNameInput = "我的 iPhone"
    @State private var addBarkInput = ""
    @State private var addDeviceNameInput = "我的 iPhone"
    @State private var showAddDevice = false
    @State private var formTip: String?
    @State private var testTip: String?
    @State private var confirmLogout = false
    @State private var renameDevice: NotifyHubDevice?
    @State private var renameText = ""

    private var hasServerToken: Bool {
        !(MeterCloudSync.persistedToken() ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private var canBind: Bool {
        !barkInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && hasServerToken
    }

    var body: some View {
        Form {
            if !hub.isBound {
                bindSection
            } else {
                accountSection
                devicesSection
                testSection
            }
        }
        .navigationTitle("BARK 推送设置")
        .navigationBarTitleDisplayMode(.inline)
        .onAppear {
            if usernameInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                let cosName = CloudUser.username.trimmingCharacters(in: .whitespacesAndNewlines)
                usernameInput = cosName.isEmpty ? hub.username : cosName
            }
            if hub.isBound { Task { await hub.refreshMe() } }
        }
        .alert("重命名这台设备", isPresented: Binding(
            get: { renameDevice != nil },
            set: { if !$0 { renameDevice = nil } }
        )) {
            TextField("设备名称", text: $renameText)
            Button("保存") {
                if let d = renameDevice {
                    Task { await hub.renameDevice(d, name: renameText) }
                }
                renameDevice = nil
            }
            Button("取消", role: .cancel) { renameDevice = nil }
        } message: {
            Text("只改这台设备在推送中心显示的名字，不影响 Bark Key 和推送。")
        }
        .alert("退出本机通道登录？", isPresented: $confirmLogout) {
            Button("退出", role: .destructive) {
                hub.logout()
                TodoReminderSync.shared.refresh(modelContext: modelContext)
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("这是“本机退出登录”，不是注销账号：只清除这台手机保存的推送登录令牌和本地缓存，服务器上的账号、设备绑定和其他手机都不受影响。换账号或借给别人登录前使用；之后要重新收推送，需要再次绑定。")
        }
    }

    // MARK: 首次绑定

    private var bindSection: some View {
        Section {
            TextField("用户名（如：涛，建议与房账用户名一致）", text: $usernameInput)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .font(.system(size: 14))
            TextField("粘贴 Bark 首页推送链接或 Key", text: $barkInput, axis: .vertical)
                .lineLimit(1...3)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .font(.system(size: 13))
                .padding(8)
                .background(Color.themeBorder.opacity(0.3))
                .clipShape(RoundedRectangle(cornerRadius: 9))
            TextField("本机名称（如：涛的 iPhone）", text: $deviceNameInput)
                .font(.system(size: 14))
            Button {
                Task { await bind() }
            } label: {
                HStack(spacing: 8) {
                    if hub.busy { ProgressView().controlSize(.small) }
                    Text("绑定账号并同步本机 Bark")
                        .font(.system(size: 14, weight: .bold))
                }
                .foregroundColor(.white)
                .frame(maxWidth: .infinity)
                .padding(.vertical, 10)
                .background(canBind ? Color.themeAccentDark : Color.themeBorder)
                .clipShape(RoundedRectangle(cornerRadius: 10))
            }
            .disabled(hub.busy || !canBind)
            if let formTip, !formTip.isEmpty {
                Text(formTip).font(.system(size: 12)).foregroundColor(.red)
            }
        } header: {
            Text("首次绑定")
        } footer: {
            Text(hasServerToken
                 ? "先在 iPhone 的 Bark App 首页复制推送链接（形如 http://服务器地址/一串字符），整段粘贴到上面，App 会自动识别 Key。因 iOS 沙盒限制，公寓管家无法直接读取 Bark 的 Key，只需粘贴这一次。用户名用于在服务器建立独立推送档案；绑定会自动使用「账号与服务器」里已保存的持久令牌，不用再填授权码。"
                 : "请先到「设置 → 服务器配置」连接服务器；连上后这里会自动使用账号持久令牌绑定 Bark 设备，不用再填授权码。")
        }
    }

    @MainActor
    private func bind() async {
        let err = await hub.register(username: usernameInput,
                                     barkText: barkInput, deviceName: deviceNameInput)
        if err == nil {
            barkInput = ""
            formTip = nil
            switch hub.lastBindMeterSync {
            case .some(true):
                testTip = "绑定成功，电表云端绑定已自动同步；建议立即发送一条通道测试通知"
            case .some(false):
                testTip = "推送账号已绑定；电表配置稍后进入电表页会自动补同步，也可在电表设置手动同步一次"
            case .none:
                testTip = "绑定成功，建议立即发送一条通道测试通知"
            }
            TodoReminderSync.shared.refresh(modelContext: modelContext)
        } else {
            formTip = err
        }
    }

    // MARK: 账号

    private var accountSection: some View {
        Section {
            HStack {
                Label("当前账号", systemImage: "person.fill")
                    .font(.system(size: 14))
                Spacer()
                Text(hub.username.isEmpty ? "已绑定" : hub.username)
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundColor(.themeAccentDark)
            }
            HStack {
                Label("绑定设备", systemImage: "iphone")
                    .font(.system(size: 14))
                Spacer()
                Text("\(hub.devices.count) 台")
                    .font(.system(size: 13))
                    .foregroundColor(.themeText3)
            }
            Button(role: .destructive) {
                confirmLogout = true
            } label: {
                Label("退出本机登录", systemImage: "rectangle.portrait.and.arrow.right")
                    .font(.system(size: 13))
            }
        } header: {
            Text("我的推送账号")
        }
    }

    // MARK: 设备

    private var devicesSection: some View {
        Section {
            if hub.devices.isEmpty {
                Text("暂无设备，请点下方添加本机 Bark")
                    .font(.system(size: 12))
                    .foregroundColor(.themeText3)
            }
            ForEach(hub.devices) { device in
                VStack(alignment: .leading, spacing: 3) {
                    HStack {
                        Text(device.displayName)
                            .font(.system(size: 14, weight: .medium))
                        Button {
                            renameText = device.displayName
                            renameDevice = device
                        } label: {
                            Image(systemName: "pencil")
                                .font(.system(size: 11, weight: .semibold))
                                .foregroundColor(.themeAccentDark)
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel("重命名设备")
                        Spacer()
                        Text(device.keyMasked ?? "")
                            .font(.system(size: 11))
                            .foregroundColor(.themeText3)
                    }
                    if let err = device.lastError, !err.isEmpty {
                        Label("最近投递异常：\(err)", systemImage: "exclamationmark.triangle.fill")
                            .font(.system(size: 11))
                            .foregroundColor(.red)
                            .lineLimit(2)
                    } else if let ok = device.lastOkAt, ok > 0 {
                        Text("最近成功：\(Date(timeIntervalSince1970: ok).formatted(date: .abbreviated, time: .shortened))")
                            .font(.system(size: 10))
                            .foregroundColor(.themeText3)
                    }
                }
                .swipeActions {
                    Button(role: .destructive) {
                        Task { await hub.removeDevice(device) }
                    } label: {
                        Label("删除", systemImage: "trash")
                    }
                }
            }

            if showAddDevice {
                VStack(spacing: 8) {
                    TextField("新设备 Bark 链接或 Key", text: $addBarkInput, axis: .vertical)
                        .lineLimit(1...3)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .font(.system(size: 13))
                        .padding(8)
                        .background(Color.themeBorder.opacity(0.3))
                        .clipShape(RoundedRectangle(cornerRadius: 9))
                    TextField("设备名称（如：备用 iPhone）", text: $addDeviceNameInput)
                        .font(.system(size: 13))
                    Button {
                        Task { await addDevice() }
                    } label: {
                        HStack(spacing: 8) {
                            if hub.busy { ProgressView().controlSize(.small) }
                            Text("添加这台设备").font(.system(size: 13, weight: .bold))
                        }
                        .foregroundColor(.white)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 8)
                        .background(addBarkInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                                   ? Color.themeBorder : Color.themeAccentDark)
                        .clipShape(RoundedRectangle(cornerRadius: 9))
                    }
                    .disabled(hub.busy || addBarkInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            } else {
                Button {
                    withAnimation { showAddDevice = true }
                } label: {
                    Label("添加手机 / 设备", systemImage: "plus.circle.fill")
                        .font(.system(size: 13, weight: .semibold))
                }
            }

            if let t = hub.statusText, !t.isEmpty {
                Text(t).font(.system(size: 11)).foregroundColor(.red)
            }
        } header: {
            Text("我的设备")
        } footer: {
            Text("同一账号最多绑 10 台手机，事件会发到每一台；点设备名旁的铅笔可自定义名称，左滑可删除。名称只是给你自己辨认用，不影响推送。")
        }
    }

    @MainActor
    private func addDevice() async {
        let code = hub.cachedEnrollCode()
        let err = await hub.register(code: code, username: hub.username,
                                     barkText: addBarkInput, deviceName: addDeviceNameInput)
        if err == nil {
            addBarkInput = ""
            showAddDevice = false
            TodoReminderSync.shared.refresh(modelContext: modelContext)
        }
    }

    // MARK: 测试

    private var testSection: some View {
        Section {
            Button {
                Task { testTip = await hub.sendTest() }
            } label: {
                HStack {
                    Label("发送通道测试通知", systemImage: "bell.badge.fill")
                        .font(.system(size: 14, weight: .semibold))
                    Spacer()
                    if hub.busy { ProgressView().controlSize(.small) }
                }
            }
            .disabled(hub.busy)
            if let testTip, !testTip.isEmpty {
                Text(testTip)
                    .font(.system(size: 12))
                    .foregroundColor(testTip.contains("已投递") ? .themeAccentDark : .red)
            }
            if let last = hub.lastSyncAt {
                Text("最近状态刷新：\(last.formatted(date: .abbreviated, time: .shortened))")
                    .font(.system(size: 10))
                    .foregroundColor(.themeText3)
            }
        } footer: {
            Text("测试事件只发送到你账号名下设备，用于验证整条链路：App → 服务器通知中心 → 自建 Bark → iPhone。")
        }
    }

    private func moduleLabel(_ module: String?) -> String {
        switch module {
        case "meter": return "电表"
        case "house": return "房源"
        case "todo": return "待办"
        case "business": return "经营"
        case "system": return "通道"
        default: return module ?? "通知"
        }
    }

    private func statusLabel(_ status: String?) -> String {
        switch status {
        case "sent": return "已送达"
        case "partial": return "部分送达"
        case "failed": return "发送失败"
        case "no_device": return "无设备"
        case "user_disabled": return "总开关关"
        case "module_disabled": return "模块关闭"
        case "pending": return "发送中"
        case "queued": return "已入队"
        case "stale": return "旧记录未回写"
        case "wechat": return "旧记录·仅微信"
        default: return status ?? ""
        }
    }

    private func statusColor(_ status: String?) -> Color {
        switch status {
        case "sent": return .themeAccentDark
        case "partial": return .orange
        case "failed": return .red
        default: return .themeText3
        }
    }
}

// MARK: - 一级菜单「远程推送」（b43）
// 统一通知设置首页：顶部总开关 + BARK/微信通道入口 + 各板块双开关（电表 / 待办 / 房源，后续扩展到期/收租）；
// Bark 绑定、多设备、通道测试与最近投递记录收进三级页 NotifyHubSettingsView；总开关在本页顶部。
// 注意与「电表监控设置 → 云端轮询」的分工：轮询开关决定服务器查不查电表，本页开关决定查出来的告警推不推到手机。

struct CloudPushSettingsView: View {
    @ObservedObject private var hub = NotifyHub.shared
    @Environment(\.modelContext) private var modelContext

    var body: some View {
        Form {
            if !hub.pushAllowed {
                Section {
                    Label("管理员已关闭推送权限", systemImage: "lock.fill")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundStyle(.red)
                    Text("服务器已关闭本账号的推送总权限，下面所有通道和板块开关都不能打开。请联系管理员在后台「用户与权限 → 推送权限」重新开启。")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
            }
            Section {
                Toggle(isOn: Binding(
                    get: { hub.channelEnabled },
                    set: { on in
                        Task {
                            await hub.updatePrefs(channelEnabled: on)
                            await hub.fetchChannels()
                            TodoReminderSync.shared.refresh(modelContext: modelContext)
                            BusinessReminderSync.shared.refresh(modelContext: modelContext)
                        }
                    }
                )) {
                    Label("Bark 推送总开关", systemImage: "bell.badge.fill")
                        .font(.system(size: 14, weight: .semibold))
                }
                .disabled(!hub.isBound || !hub.pushAllowed)
                Toggle(isOn: Binding(
                    get: { hub.pushAllowed && hub.wechatSettings.enabled },
                    set: { on in
                        var s = hub.wechatSettings
                        s.enabled = on
                        Task {
                            await hub.saveWeChatSettings(s)
                            await hub.fetchChannels()
                        }
                    }
                )) {
                    Label("微信公众号推送总开关", systemImage: "message.badge.filled.fill")
                        .font(.system(size: 14, weight: .semibold))
                }
                .disabled(!hub.isBound || !hub.pushAllowed)
                Toggle(isOn: Binding(
                    get: { hub.pushAllowed && hub.wecomEnabled },
                    set: { on in
                        Task {
                            _ = await hub.saveWeComSettings(enabled: on)
                            await hub.fetchChannels()
                        }
                    }
                )) {
                    Label("企业微信推送总开关", systemImage: "building.2.crop.circle.fill")
                        .font(.system(size: 14, weight: .semibold))
                }
                .disabled(!hub.isBound || !hub.pushAllowed || !hub.wecomGlobalEnabled || hub.wecomUserId.isEmpty)
                Toggle(isOn: Binding(
                    get: { hub.pushAllowed && hub.robotUserEnabled },
                    set: { on in
                        Task { _ = await hub.saveRobotSettings(enabled: on) }
                    }
                )) {
                    Label("微信机器人推送总开关", systemImage: "person.crop.circle.badge.checkmark")
                        .font(.system(size: 14, weight: .semibold))
                }
                .disabled(!hub.isBound || !hub.pushAllowed || !hub.robotGlobalEnabled || !hub.robotBound)
            } header: {
                Text("推送总开关")
            } footer: {
                Text(hub.isBound
                     ? "四个总开关互相独立：Bark、企业微信、微信机器人都是主通道，任一通畅即可接收；微信公众号是独立副本。机器人未绑定、后台通道关闭或本账号开关关闭时，对应列会自动变灰。"
                     : "先到下方「通道总览」绑定 Bark 账号，绑定后总开关才可操作。")
            }

            Section {
                VStack(alignment: .leading, spacing: 7) {
                    HStack(alignment: .top, spacing: 8) {
                        Circle()
                            .fill(overallChannelColor)
                            .frame(width: 9, height: 9)
                            .padding(.top, 4)
                        Text(hub.channelSummaryText)
                            .font(.system(size: 13, weight: .semibold))
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    if !hub.channelsError.isEmpty {
                        Text("状态读取失败：\(hub.channelsError)")
                            .font(.system(size: 11))
                            .foregroundStyle(.red)
                    }
                    ForEach(hub.channelWarnings, id: \.self) { warning in
                        Text(warning)
                            .font(.system(size: 11))
                            .foregroundStyle(.red)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .padding(.vertical, 2)
            } header: {
                Text("当前状态")
            } footer: {
                Text("绿点＝已配置且通畅；红点＝已配置但当前不通，下面直接给失败原因；灰点＝未配置或总开关已关闭。")
            }

            Section {
                NavigationLink {
                    NotifyHubSettingsView()
                } label: {
                    HStack(spacing: 8) {
                        Label {
                            VStack(alignment: .leading, spacing: 2) {
                                Text("BARK 推送设置")
                                Text(barkSummary)
                                    .font(.caption2)
                                    .foregroundStyle(hub.isBound ? Color.secondary : Color.red)
                                if let reason = channelReason("bark") {
                                    Text(reason)
                                        .font(.caption2)
                                        .foregroundStyle(.red)
                                        .lineLimit(2)
                                }
                            }
                        } icon: {
                            Image(systemName: "bell.badge.fill")
                        }
                        Spacer(minLength: 4)
                        channelDot("bark")
                    }
                }
                NavigationLink {
                    WeChatPushSettingsView()
                } label: {
                    HStack(spacing: 8) {
                        Label {
                            VStack(alignment: .leading, spacing: 2) {
                                Text("微信公众号推送设置")
                                Text(wechatSummary)
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                                if let reason = channelReason("wechat") {
                                    Text(reason)
                                        .font(.caption2)
                                        .foregroundStyle(.red)
                                        .lineLimit(2)
                                }
                            }
                        } icon: {
                            Image(systemName: "message.badge.filled.fill")
                        }
                        Spacer(minLength: 4)
                        channelDot("wechat")
                    }
                }
                NavigationLink {
                    WeComPushSettingsView()
                } label: {
                    HStack(spacing: 8) {
                        Label {
                            VStack(alignment: .leading, spacing: 2) {
                                Text("企业微信推送设置")
                                Text(wecomSummary)
                                    .font(.caption2)
                                    .foregroundStyle(hub.wecomReady ? Color.secondary : Color.red)
                                if let reason = channelReason("wecom") {
                                    Text(reason)
                                        .font(.caption2)
                                        .foregroundStyle(.red)
                                        .lineLimit(2)
                                }
                            }
                        } icon: {
                            Image(systemName: "building.2.crop.circle.fill")
                        }
                        Spacer(minLength: 4)
                        channelDot("wecom")
                    }
                }
                NavigationLink {
                    RobotPushSettingsView()
                } label: {
                    HStack(spacing: 8) {
                        Label {
                            VStack(alignment: .leading, spacing: 2) {
                                Text("微信机器人推送设置")
                                Text(robotSummary)
                                    .font(.caption2)
                                    .foregroundStyle(hub.robotReady ? Color.secondary : Color.red)
                                if let reason = channelReason("robot") {
                                    Text(reason)
                                        .font(.caption2)
                                        .foregroundStyle(.red)
                                        .lineLimit(2)
                                }
                            }
                        } icon: {
                            Image(systemName: "person.crop.circle.badge.checkmark")
                        }
                        Spacer(minLength: 4)
                        channelDot("robot")
                    }
                }
            } header: {
                Text("通道总览")
            } footer: {
                Text(channelOverviewFooter)
            }

            Section {
                moduleSwitch("电表推送", icon: "bolt.fill",
                             isOn: Binding(
                                get: { hub.meterModuleEnabled || hub.meterWechatModuleEnabled
                                    || hub.wecomModuleEnabled("meter") || hub.robotModuleEnabled("meter") },
                                set: { on in Task {
                                    await hub.updatePrefs(meterEnabled: on, meterWechatEnabled: on)
                                    _ = await hub.saveWeComSettings(modules: ["meter": on])
                                    _ = await hub.saveRobotSettings(modules: ["meter": on])
                                } }
                             ),
                             enabled: hub.pushAllowed && (barkModuleAvailable || wechatModuleAvailable
                                || wecomModuleAvailable || robotModuleAvailable))
                moduleSwitch("待办提醒", icon: "checklist",
                             isOn: Binding(
                                get: { hub.todoModuleEnabled || hub.todoWechatModuleEnabled
                                    || hub.wecomModuleEnabled("todo") || hub.robotModuleEnabled("todo") },
                                set: { on in Task {
                                    await hub.updatePrefs(todoEnabled: on, todoWechatEnabled: on)
                                    _ = await hub.saveWeComSettings(modules: ["todo": on])
                                    _ = await hub.saveRobotSettings(modules: ["todo": on])
                                    TodoReminderSync.shared.refresh(modelContext: modelContext)
                                } }
                             ),
                             enabled: hub.pushAllowed && (barkModuleAvailable || wechatModuleAvailable
                                || wecomModuleAvailable || robotModuleAvailable))
                moduleSwitch("经营提醒", icon: "calendar.badge.clock",
                             isOn: Binding(
                                get: { hub.businessModuleEnabled || hub.businessWechatModuleEnabled
                                    || hub.wecomModuleEnabled("business") || hub.robotModuleEnabled("business") },
                                set: { on in Task {
                                    await hub.updatePrefs(businessEnabled: on, businessWechatEnabled: on)
                                    _ = await hub.saveWeComSettings(modules: ["business": on])
                                    _ = await hub.saveRobotSettings(modules: ["business": on])
                                    BusinessReminderSync.shared.refresh(modelContext: modelContext)
                                } }
                             ),
                             enabled: hub.pushAllowed && (barkModuleAvailable || wechatModuleAvailable
                                || wecomModuleAvailable || robotModuleAvailable))
                moduleSwitch("房源推送", icon: "building.2.fill",
                             isOn: Binding(
                                get: { hub.houseModuleEnabled || hub.houseWechatModuleEnabled
                                    || hub.wecomModuleEnabled("house") },
                                set: { on in Task {
                                    await hub.updatePrefs(houseEnabled: on, houseWechatEnabled: on)
                                    _ = await hub.saveWeComSettings(modules: ["house": on])
                                } }
                             ),
                             enabled: hub.pushAllowed && (barkModuleAvailable || wechatModuleAvailable || wecomModuleAvailable))
            } header: {
                Text("板块通知开关")
            } footer: {
                Text(moduleFooter)
            }

            deliverySection
        }
        .navigationTitle("远程推送")
        .navigationBarTitleDisplayMode(.inline)
        .onAppear {
            guard hub.isBound else { return }
            Task {
                await hub.refreshMe()
                await hub.fetchChannels()
                await hub.fetchWeChatSettings()
                await hub.fetchWeComSettings()
                await hub.fetchRobotSettings()
                TodoReminderSync.shared.refresh(modelContext: modelContext)
                BusinessReminderSync.shared.refresh(modelContext: modelContext)
            }
        }
    }

    /// 通道可用性只认服务端聚合状态：总开关关闭、通道未配置、或关键参数不完整时，
    /// 板块开关强制显示关闭并禁用，避免出现“通道都关了但板块还亮着”的假象。
    private func channelAvailable(_ key: String) -> Bool {
        guard hub.isBound, let health = hub.channelHealth(key) else { return false }
        return health.configured == true && health.enabled == true
    }
    private var barkModuleAvailable: Bool { channelAvailable("bark") }
    private var wechatModuleAvailable: Bool { channelAvailable("wechat") }
    private var wecomModuleAvailable: Bool { channelAvailable("wecom") }
    private var robotModuleAvailable: Bool { channelAvailable("robot") }

    /// b62：最近投递统一放在「远程推送」上级页，BARK/微信/企微三条通道共用。
    private var deliverySection: some View {
        Section {
            if hub.events.isEmpty {
                Text("暂无投递记录")
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
            }
            ForEach(Array(hub.events.prefix(20))) { event in
                VStack(alignment: .leading, spacing: 4) {
                    HStack(alignment: .top, spacing: 6) {
                        Text(event.title ?? "通知")
                            .font(.system(size: 13, weight: .medium))
                            .lineLimit(1)
                        Spacer(minLength: 4)
                        Text(deliveryStatusLabel(event.status))
                            .font(.system(size: 10, weight: .semibold))
                            .foregroundStyle(deliveryStatusColor(event.status))
                    }
                    if let body = event.body, !body.isEmpty {
                        Text(body)
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                            .lineLimit(2)
                    }
                    HStack(spacing: 5) {
                        ForEach(deliveryChannels(event)) { channel in
                            Text(channel.displayName)
                                .font(.system(size: 9, weight: .semibold))
                                .padding(.horizontal, 5)
                                .padding(.vertical, 2)
                                .background(channel.ok == false ? Color.red.opacity(0.12) : Color.accentColor.opacity(0.12))
                                .foregroundStyle(channel.ok == false ? Color.red : Color.accentColor)
                                .clipShape(Capsule())
                        }
                        Text("·")
                            .font(.system(size: 9))
                            .foregroundStyle(.secondary)
                        Text("\(event.at ?? "") · \(moduleLabel(event.module))")
                            .font(.system(size: 10))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                    if let failed = event.channels?.first(where: { $0.ok == false && !($0.error ?? "").isEmpty }),
                       let reason = failed.error, !reason.isEmpty {
                        Text("\(failed.displayName)失败：\(reason)")
                            .font(.system(size: 10))
                            .foregroundStyle(.red)
                            .lineLimit(2)
                    }
                }
                .padding(.vertical, 3)
            }
        } header: {
            Text("最近投递")
        } footer: {
            Text("四个通道共用一个投递记录；左侧胶囊是来源通道，右侧是整体送达状态。机器人显示“已入队”，表示消息已写入手机插件队列。旧记录没有通道字段时按历史状态推断，显示“未知通道”。")
        }
    }

    private func deliveryChannels(_ event: NotifyHubEvent) -> [NotifyHubEventChannel] {
        if let channels = event.channels, !channels.isEmpty { return channels }
        if event.status == "wechat" {
            return [NotifyHubEventChannel(key: "wechat", name: "微信公众号", ok: true,
                                          status: "sent", error: nil, sent: nil, total: nil)]
        }
        if event.status == "wecom" {
            return [NotifyHubEventChannel(key: "wecom", name: "企业微信", ok: true,
                                          status: "sent", error: nil, sent: nil, total: nil)]
        }
        if (event.total ?? 0) > 0 {
            return [NotifyHubEventChannel(key: "bark", name: "BARK", ok: event.status == "sent",
                                          status: event.status, error: nil,
                                          sent: event.sent, total: event.total)]
        }
        return [NotifyHubEventChannel(key: "unknown", name: "未知通道", ok: nil,
                                      status: event.status, error: nil, sent: nil, total: nil)]
    }

    private func deliveryStatusLabel(_ status: String?) -> String {
        switch status {
        case "sent": return "已送达"
        case "partial": return "部分送达"
        case "failed": return "发送失败"
        case "no_device": return "无设备"
        case "user_disabled": return "总开关关"
        case "module_disabled": return "模块关闭"
        case "pending": return "发送中"
        case "queued": return "已入队"
        case "stale": return "旧记录未回写"
        case "wechat": return "仅微信"
        case "wecom": return "仅企微"
        default: return status ?? ""
        }
    }

    private func deliveryStatusColor(_ status: String?) -> Color {
        switch status {
        case "sent": return .themeAccentDark
        case "partial": return .orange
        case "failed": return .red
        default: return .themeText3
        }
    }

    private func moduleLabel(_ module: String?) -> String {
        switch module {
        case "meter": return "电表"
        case "house": return "房源"
        case "todo": return "待办"
        case "business": return "经营"
        case "system": return "通道"
        default: return module ?? "通知"
        }
    }

    /// 板块“接收/不接收”总开关：一次同步 Bark、公众号、企微、机器人四个通道，
    /// 避免用户在四个通道里分别对同一板块做相反设置。
    private func moduleSwitch(_ title: String, icon: String,
                              isOn: Binding<Bool>, enabled: Bool) -> some View {
        HStack(spacing: 8) {
            Image(systemName: icon)
                .font(.system(size: 14, weight: .semibold))
                .foregroundStyle(Color.themeAccent)
                .frame(width: 18)
            Text(title)
                .font(.system(size: 14, weight: .semibold))
                .foregroundStyle(.primary)
                .lineLimit(1)
                .minimumScaleFactor(0.85)
            Spacer(minLength: 8)
            Toggle("", isOn: isOn)
                .labelsHidden()
                .toggleStyle(.switch)
                .disabled(!enabled)
                .accessibilityLabel("接收\(title)")
        }
        .padding(.vertical, 5)
    }

    /// 每个板块两行：上行标题，下行三等分开关。标准开关尺寸，避免标题被挤掉、开关互相压住。
    private func moduleRow(_ title: String, icon: String,
                           bark: Binding<Bool>, wechat: Binding<Bool>, wecom: Binding<Bool>,
                           robot: Binding<Bool>, robotEnabled: Bool = true) -> some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(spacing: 7) {
                Image(systemName: icon)
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(Color.themeAccent)
                    .frame(width: 18)
                Text(title)
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.85)
            }
            VStack(spacing: 7) {
                HStack(spacing: 0) {
                    channelToggle("BARK", isOn: bark, enabled: barkModuleAvailable)
                    channelToggle("公众号", isOn: wechat, enabled: wechatModuleAvailable)
                }
                HStack(spacing: 0) {
                    channelToggle("企微", isOn: wecom, enabled: wecomModuleAvailable)
                    channelToggle("机器人", isOn: robot,
                                  enabled: robotModuleAvailable && robotEnabled)
                }
            }
        }
        .padding(.vertical, 5)
    }

    private func channelToggle(_ label: String, isOn: Binding<Bool>, enabled: Bool) -> some View {
        VStack(spacing: 3) {
            Toggle("", isOn: isOn)
                .labelsHidden()
                .toggleStyle(.switch)
                .disabled(!enabled)
                .accessibilityLabel("\(label)推送")
            Text(label)
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(enabled ? Color.secondary : Color.secondary.opacity(0.45))
                .lineLimit(1)
                .minimumScaleFactor(0.8)
        }
        .frame(maxWidth: .infinity)
    }

    private func channelDot(_ key: String) -> some View {
        let state = hub.channelHealth(key)?.state
        let color: Color = state == "green" ? .green : (state == "red" ? .red : .gray)
        return Circle()
            .fill(color)
            .frame(width: 9, height: 9)
            .accessibilityLabel(state == "green" ? "通畅" : (state == "red" ? "不通" : "未配置或已关闭"))
    }

    private func channelReason(_ key: String) -> String? {
        guard let health = hub.channelHealth(key), health.isRed,
              let reason = health.reason?.trimmingCharacters(in: .whitespacesAndNewlines),
              !reason.isEmpty else { return nil }
        return reason
    }

    private var overallChannelColor: Color {
        if hub.channels.contains(where: { $0.isGreen }) { return .green }
        if hub.channels.contains(where: { $0.isRed }) { return .red }
        return .gray
    }

    private var barkSummary: String {
        guard hub.isBound else { return "未绑定 · 点此绑定 Bark 账号" }
        let name = hub.username.isEmpty ? "已绑定" : hub.username
        return "\(name) · \(hub.devices.count) 台设备 · \(hub.channelEnabled ? "总开关开" : "总开关关")"
    }

    private var wechatSummary: String {
        guard hub.isBound else { return "未绑定服务器，绑定后可配置" }
        let s = hub.wechatSettings
        if !s.enabled { return "未开启 · 点此配置" }
        let count = [s.serverChan.enabled, s.pushPlus.enabled,
                     s.wxPusher.enabled, s.miao.enabled].filter { $0 }.count
        return count == 0 ? "已开启 · 尚未选渠道" : "已开启 · \(count) 个渠道"
    }

    private var wecomSummary: String {
        guard hub.isBound else { return "未绑定服务器，绑定后可配置" }
        if !hub.wecomGlobalEnabled { return "后台通道未开启" }
        if !hub.wecomEnabled { return "未开启 · 点此接入" }
        if hub.wecomUserId.isEmpty { return "已开启 · 还没填 UserID" }
        return "已接入 · \(hub.wecomUserId)"
    }

    private var robotSummary: String {
        guard hub.isBound else { return "未绑定服务器，绑定后可查看机器人" }
        if !hub.robotGlobalEnabled { return "后台通道未开启" }
        if !hub.robotBound { return "未绑定 · 点此查看机器人微信号和绑定方法" }
        if !hub.robotUserEnabled { return "已绑定 · 本账号机器人开关关" }
        let label = hub.robotBindingLabel.isEmpty ? "微信已绑定" : hub.robotBindingLabel
        return (hub.robotOnline ? "已绑定 · " : "已绑定但插件离线 · ") + label
    }

    private var channelOverviewFooter: String {
        var text = "绿点＝已配置且通畅；红点＝已配置但当前不通，行内会直接显示原因；灰点＝未配置或总开关已关闭。"
        if !hub.isBound {
            text = "尚未绑定服务器推送账号；绑定后这里会显示四个通道的实时状态灯。" + "\n" + text
        }
        if !hub.channelWarnings.isEmpty {
            text += "\n当前失败原因已在上方「当前状态」逐条列出。"
        }
        return text + "\nBARK、企业微信、微信机器人都是主通道，任一配置通畅即可接收；微信公众号是独立副本通道。四个通道各自开关打开就接收，不依赖其他通道是否开启；关掉就停止。"
    }

    private var moduleFooter: String {
        if !hub.isBound {
            return "请先绑定 BARK 推送通道；微信公众号和企微也都使用同一个服务器账号。"
        }
        var text = "每个板块只保留一个“接收/不接收”开关：打开后由服务器按后台设定的主/备通道投递，不再要求你在四个通道里分别设置；关掉后这个板块的所有通道都停止。"
        text += "\n房源播报的机器人固定走房源群，不受本行开关影响；其余通道由本行统一控制。"
        text += "\n电表“服务器要不要轮询查询”仍在「电表监控设置 → 云端轮询」，与本页通知开关相互独立。"
        return text
    }
}

struct MeterTemplateEditView: View {
    let eventKey: String
    let navTitle: String

    @ObservedObject private var hub = NotifyHub.shared
    @State private var title = ""
    @State private var subtitle = ""
    @State private var bodyText = ""
    @State private var showTime = true
    @State private var loaded = false
    @State private var busy = false
    @State private var message: String?

    var body: some View {
        Form {
            Section {
                TextField("主标题", text: $title)
                TextField("副标题（可留空）", text: $subtitle)
            } header: {
                Text("标题")
            }

            Section {
                TextEditor(text: $bodyText)
                    .frame(minHeight: 110)
                    .font(.system(size: 13))
            } header: {
                Text("正文")
            }

            Section {
                Toggle("通知中显示时间", isOn: $showTime)
            } header: {
                Text("时间")
            } footer: {
                Text("关闭后正文中的 {time} 自动隐藏，并清理多余空格与标点。")
            }

            Section {
                Text("可用占位符：{label} 房号、{uid} 户号、{remain} 剩余电量、{threshold} 阈值、{time} 时间。留空字段自动回退默认文案。")
                    .font(.system(size: 11))
                    .foregroundColor(.themeText3)
            }

            Section {
                Button {
                    Task { await save() }
                } label: {
                    Label("保存文案", systemImage: "square.and.arrow.down")
                }
                .disabled(busy || !hub.isBound)

                Button {
                    Task {
                        busy = true
                        message = await hub.previewMeterTemplate(eventKey)
                        busy = false
                    }
                } label: {
                    Label("预览（真实推一条）", systemImage: "paperplane.fill")
                }
                .disabled(busy || !hub.isBound)

                if let message {
                    Text(message)
                        .font(.system(size: 11))
                        .foregroundColor(.themeText3)
                }
            }
        }
        .navigationTitle(navTitle)
        .navigationBarTitleDisplayMode(.inline)
        .onAppear {
            guard !loaded else { return }
            loaded = true
            Task { await load() }
        }
    }

    private func load() async {
        busy = true
        do {
            let set = try await hub.loadMeterTemplates()
            if let tpl = eventKey == "off" ? set.off : set.low {
                title = tpl.title
                subtitle = tpl.subtitle
                bodyText = tpl.body
                showTime = tpl.showTime
            }
            message = nil
        } catch {
            message = "加载失败：\(error.localizedDescription)"
        }
        busy = false
    }

    private func save() async {
        busy = true
        let tpl = MeterTemplate(
            title: title.trimmingCharacters(in: .whitespacesAndNewlines),
            subtitle: subtitle.trimmingCharacters(in: .whitespacesAndNewlines),
            body: bodyText.trimmingCharacters(in: .whitespacesAndNewlines),
            showTime: showTime)
        do {
            _ = try await hub.saveMeterTemplate(eventKey, tpl: tpl)
            message = "已保存并在后续通知生效"
        } catch {
            message = "保存失败：\(error.localizedDescription)"
        }
        busy = false
    }
}


// MARK: - 微信机器人推送设置（App 端）

struct RobotPushSettingsView: View {
    @ObservedObject private var hub = NotifyHub.shared
    @State private var showBindGuide = false
    @State private var confirmUnbind = false
    @State private var actionMessage: String?
    @State private var busy = false

    private let poll = Timer.publish(every: 3, on: .main, in: .common).autoconnect()

    var body: some View {
        Form {
            Section {
                HStack(alignment: .top, spacing: 9) {
                    Circle()
                        .fill(stateColor)
                        .frame(width: 10, height: 10)
                        .padding(.top, 4)
                    VStack(alignment: .leading, spacing: 5) {
                        Text(stateTitle)
                            .font(.system(size: 14, weight: .semibold))
                        Text(hub.robot.reason ?? "正在读取机器人通道状态…")
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        if !hub.robotLastError.isEmpty {
                            Text("读取失败：\(hub.robotLastError)")
                                .font(.system(size: 11))
                                .foregroundStyle(.red)
                        }
                    }
                    Spacer(minLength: 0)
                }
                .padding(.vertical, 3)
            } header: {
                Text("通道状态")
            } footer: {
                Text("机器人插件超过 \(max(1, (hub.robot.offlineAfterSec ?? 180) / 60)) 分钟没拉队列会判离线。离线时其他通道不受影响，恢复插件后自动继续。")
            }

            Section {
                if hub.robotBound {
                    LabeledContent("已绑定微信") {
                        Text(hub.robotBindingLabel.isEmpty ? "微信已绑定" : hub.robotBindingLabel)
                            .foregroundStyle(.primary)
                    }
                    if let at = hub.robot.binding?.boundAt, !at.isEmpty {
                        LabeledContent("绑定时间", value: at)
                    }
                    Button {
                        showBindGuide = true
                    } label: {
                        Label("查看机器人微信号和绑定方法", systemImage: "qrcode")
                    }
                } else {
                    Button {
                        showBindGuide = true
                    } label: {
                        Label("立即绑定微信机器人", systemImage: "person.badge.plus")
                    }
                    Text("绑定需要你在微信里主动给机器人发一条「绑定」，App 不能代替微信授权。点上面按钮会弹出机器人微信号和步骤。")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                }
            } header: {
                Text("绑定微信")
            } footer: {
                Text("绑定关系保存在服务器；换手机、重装 App 后仍是同一个微信，不用重新绑。")
            }

            Section {
                Toggle("本账号接收机器人推送", isOn: Binding(
                    get: { hub.robotUserEnabled },
                    set: { on in
                        Task { actionMessage = await hub.saveRobotSettings(enabled: on) }
                    }
                ))
                .disabled(!hub.robotGlobalEnabled || !hub.robotBound)
                .font(.system(size: 14, weight: .semibold))

                Text("房源推送固定走后台设置的房源播报群；电表、待办、经营和系统通知私聊发到你绑定的这个微信。")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
            } header: {
                Text("接收范围")
            } footer: {
                Text("每个板块还可以在上级「远程推送 → 板块通知开关」的机器人列单独开关；这里只控制本账号的总开关。")
            }

            Section {
                Button {
                    Task {
                        busy = true
                        actionMessage = await hub.testRobot()
                        busy = false
                    }
                } label: {
                    Label("发送机器人通道测试", systemImage: "paperplane")
                }
                .disabled(busy || !hub.robotBound || !hub.robotGlobalEnabled)

                if hub.robotBound {
                    Button(role: .destructive) {
                        confirmUnbind = true
                    } label: {
                        Label("立即解绑", systemImage: "person.badge.minus")
                    }
                    .disabled(busy)
                }
            } header: {
                Text("测试与解绑")
            } footer: {
                Text("测试消息只发到你绑定的微信私聊。App 立即解绑和微信里发「解绑」效果一样，都会删除同一条绑定记录。")
            }

            if let actionMessage, !actionMessage.isEmpty {
                Section {
                    Text(actionMessage)
                        .font(.system(size: 12))
                        .foregroundStyle(actionMessage.contains("已") || actionMessage.contains("已入队") ? Color.green : Color.red)
                }
            }
        }
        .navigationTitle("微信机器人推送")
        .navigationBarTitleDisplayMode(.inline)
        .task {
            await hub.fetchRobotSettings()
            await hub.fetchChannels()
        }
        .onReceive(poll) { _ in
            guard !busy else { return }
            Task {
                await hub.fetchRobotSettings()
                await hub.fetchChannels()
            }
        }
        .sheet(isPresented: $showBindGuide) {
            RobotBindGuideSheet()
        }
        .alert("确认解绑微信机器人？", isPresented: $confirmUnbind) {
            Button("取消", role: .cancel) {}
            Button("解绑", role: .destructive) {
                Task {
                    busy = true
                    actionMessage = await hub.unbindRobot()
                    busy = false
                }
            }
        } message: {
            Text("解绑后本账号不再收到电表、待办、经营等机器人私聊；房源播报群不受影响。以后想恢复，重新给机器人发「绑定」。")
        }
    }

    private var stateColor: Color {
        switch hub.robot.state {
        case "green": return .green
        case "red": return .red
        default: return .gray
        }
    }

    private var stateTitle: String {
        if !hub.isBound { return "未绑定服务器账号" }
        if !hub.robotGlobalEnabled { return "后台机器人通道未开启" }
        if !hub.robotBound { return "微信机器人未绑定" }
        if !hub.robotUserEnabled { return "本账号机器人推送已关闭" }
        if !hub.robotOnline { return "机器人插件离线" }
        return "机器人通道通畅"
    }
}

struct RobotBindGuideSheet: View {
    @ObservedObject private var hub = NotifyHub.shared
    @Environment(\.dismiss) private var dismiss
    @State private var copied = false

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("机器人微信号")
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundStyle(.secondary)
                        Text(robotAccount)
                            .font(.system(size: 22, weight: .bold, design: .rounded))
                            .textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                        if robotAccount == "未配置" {
                            Text("后台还没填写机器人微信号。可以现在到房源群或麻将群里点开机器人头像，查看并添加；管理员填写后这里会自动显示。")
                                .font(.system(size: 11))
                                .foregroundStyle(.orange)
                                .fixedSize(horizontal: false, vertical: true)
                        } else {
                            Button {
                                UIPasteboard.general.string = robotAccount
                                copied = true
                            } label: {
                                Label(copied ? "已复制" : "复制机器人微信号", systemImage: copied ? "checkmark" : "doc.on.doc")
                            }
                            .buttonStyle(.bordered)
                        }
                    }
                    .padding(14)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Color(.secondarySystemBackground))
                    .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))

                    VStack(alignment: .leading, spacing: 12) {
                        Text("绑定方法")
                            .font(.system(size: 15, weight: .semibold))
                        stepRow("1", "打开微信，搜索上面的机器人微信号，添加好友。")
                        stepRow("2", "进入和机器人的私聊，发送两个字：绑定。")
                        stepRow("3", "机器人会回复 6 位绑定码和一个链接；打开链接，填写你的公寓管家用户名。")
                        stepRow("4", "显示绑定成功后回到这个页面，状态会在 3 秒内自动变成“已绑定”，不用手动刷新。")
                    }

                    if hub.robotBound {
                        VStack(alignment: .leading, spacing: 5) {
                            Text("当前已绑定：\(hub.robotBindingLabel)")
                                .font(.system(size: 13, weight: .semibold))
                                .foregroundStyle(.green)
                            Text("如果要换微信，先在微信里给机器人发「解绑」，再用新微信发「绑定」。")
                                .font(.system(size: 11))
                                .foregroundStyle(.secondary)
                        }
                    } else {
                        Text("注意：绑定必须由你本人在微信里发消息完成，App 不能读取或代替你的微信身份。")
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                    }
                }
                .padding(18)
            }
            .navigationTitle("绑定微信机器人")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { dismiss() }
                }
            }
        }
        .presentationDetents([.medium, .large])
    }

    private var robotAccount: String {
        let s = hub.robotChannelAccount.trimmingCharacters(in: .whitespacesAndNewlines)
        return s.isEmpty ? "未配置" : s
    }

    private func stepRow(_ num: String, _ text: String) -> some View {
        HStack(alignment: .top, spacing: 10) {
            Text(num)
                .font(.system(size: 11, weight: .bold))
                .foregroundStyle(.white)
                .frame(width: 20, height: 20)
                .background(Color.accentColor)
                .clipShape(Circle())
            Text(text)
                .font(.system(size: 13))
                .foregroundStyle(.primary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}
