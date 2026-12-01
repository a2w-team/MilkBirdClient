# Personal HTTP 契约 v1

所有路由位于 `/api/v1/personal/`，请求和响应使用 UTF-8 JSON。成功对象无统一外层，错误为 `{"error":"<code>"}`。接口通过 `Authorization: Bearer <token>` 识别成员。缺少有效登录返回 `401 unauthorized`。按 ID 读取或修改其他成员的数据返回 `404 not_found`。

## 查房、申请与查询

| 方法和路径 | 请求 | 响应 |
|---|---|---|
| `POST meeting-rooms/search` | `{date, start, end, building?, minCapacity?, limit?}` | `200 {slot, rooms}`。每个房间有 `roomId, name, building, capacity, hasWorkflow, quoteId, expiresAt` |
| `POST meeting-bookings` | `{quoteId, title, idempotencyKey}` | `202 {operationId, status: "awaiting_approval", expiresAt}` |
| `POST meeting-bookings/:id/cancel` | `{idempotencyKey}`，路径 ID 为此前操作返回的 `bookingId` | `202`，与预约申请回执同形 |
| `GET operations/:id` | 路径 ID 为 `operationId` | `200 {operationId, status, action, expiresAt, bookingId, canonicalPreview}` |
| `GET approvals` | 无 | `200 {approvals: [...]}`，仅包含本人未决且未过期的审批 |
| `POST approvals/:id/confirm` | `{previewSha256, approvalNonce}`、独立设备确认凭据 | `202 {operationId, status: "queued"}` |
| `POST approvals/:id/reject` | 与确认相同 | `200 {operationId, status: "rejected"}` |

- `date` 为有效公历日期 `YYYY-MM-DD`，`start` 和 `end` 为同一天内的 `HH:MM`，采用校方北京时间 UTC+8，起点早于终点。返回的 `slot` 包含这三个字段。时间段按半开区间匹配。
- `building` 为楼栋键，`minCapacity` 默认为 1，范围为 1–1000，`limit` 默认为 20，范围为 1–20。预约标题、幂等键及楼栋筛选为去除首尾空白后的非空字符串，最多 120 个字符。参数无效返回 `400 invalid_request`。
- quote 绑定成员、房间和时段，默认 120 秒有效。第一次受理后消费该 quote。用相同标题及新键重复提交同一个 quote 时收敛到原操作。标题不同或原审批已拒绝或过期时，新键返回 `409 quote_consumed`，需重新搜房。尚未消费的 quote 过期时返回 `409 quote_expired`。
- 用 `(memberId, action, idempotencyKey)` 存储请求摘要。相同键和同一规范化请求重放时返回原始 `202` 受理回执，最新状态通过 `GET operations/:id` 读取。相同键和不同内容返回 `409 idempotency_conflict`。取消审批拒绝、过期或失败后可用新键重试。已有待确认、正在执行、结果不明或成功的取消操作时，新键收敛到该操作。
- `bookingId` 是 Hub 内部预订 ID，尚未取得可引用的预订时为空。对不可取消的预订返回 `409 booking_not_cancellable`。`expiresAt` 是 RFC 3339 UTC 时间，操作进入队列后仍保留原审批截止时间。

## 冻结审批与事件

审批项包含 `id`、`operationId`、`canonicalPreview`、`previewSha256`、`approvalNonce`、`expiresAt`。预览包含 `action`（`book` 或 `cancel`）、`roomId`、`name`、`building`、`capacity`、`hasWorkflow`、`date`、`start`、`end` 和 `title`，取消时另有 `bookingId`。摘要是冻结预览按键排序、无多余空格、保留 Unicode 的 UTF-8 JSON 字节的 SHA-256 小写十六进制。客户端展示冻结字段并回传服务端给出的摘要和 nonce。待确认期默认 300 秒。

- 确认和拒绝均需要登录 Bearer 和独立设备确认凭据。仅有普通 Bearer 或设备凭据无效时返回 `403 confirmation_required`。Dev 使用预配置的 `X-MilkBird-Device-Confirmation`，只通过本机回环 Hub 和 Tray 进程内存持有。Dev Tray 配置设备凭据后会在启动和成员切换时主动同步审批。生产使用设备 Keychain 与 LAContext，或 Hub 同源 WebAuthn。
- 摘要或 nonce 不匹配返回 `409 approval_preview_mismatch`，预览过期返回 `409 approval_expired`，已经处理返回 `409 approval_already_decided`。确认和拒绝竞争时只有一个能提交成功。
- 创建操作、冻结审批、保存幂等记录以及写入 `approval.requested` 在同一事务完成。事件包含 `operationId, approvalId`。审批决定使用带状态和过期条件的原子更新，决定和 `booking.updated` 同一事务提交。
- 已批准的操作按 `awaiting_approval → queued → submitting → booked | provider_pending | cancelled | failed | outcome_unknown` 推进。拒绝变为 `rejected`，未决项超过截止时间读作 `expired`。worker 在调用本机 Provider 之前持久化 `submitting`，在 Provider 返回后原子保存结论、预订和 `booking.updated`。校方结果未明时只对账，提交过程中重启也走对账。校方待审和结果未明均可在对账后更新。结束事件包含 `operationId, approvalId, bookingId, status`，决定事件包含操作 ID、审批 ID 和状态。
- `GET /api/v1/events?after=<seq>&wait=<seconds>` 返回 `{events, lastSeq}`。事件按成员过滤，`lastSeq` 表示服务端扫描到的水位。空批次也可能提高水位。Tray 按 `(hub_origin, member_id)` 持久化水位，审批事件在列表刷新成功后推进。

## 本机 RoomProvider

默认 Mock Provider 使用固定校园房间、楼栋、容量与校方待审批房型。Mock Hub 用 `--db` 保留 Personal 状态、登录凭据的哈希与全局事件序列。同一个数据库由一个 Mock Hub 进程使用。需求、匹配、群聊仍为开发演示数据。

本机 HKUST-GZ Provider 加载指定 checkout 的 `booking_client.py`，使用成员明确配置的本地 `.session.json` 或 `.token.json`。校方凭据只供本机 Provider 与校方 SSO/Booking 通信。Hub 的云端接口与 MCP 工具均不接收这些凭据。

| Personal 字段或行为 | 校方映射 |
|---|---|
| 日期/时段、楼栋、容量 | `get_room_list` 的 `timeslot` 为整日范围数组，`booking_timeslot` 为指定范围数组。范围格式 `YYYYMMDDHHMM-YYYYMMDDHHMM`。楼栋用 `building`，容量在适配层筛选，`page` 从 1 开始，`page_size <= 30` |
| 房间与可用性 | `room_key → roomId`，校方房间名、楼栋键或路径及容量映射为展示字段。提交前用 `get_book_detail` 复验时段、冲突及审批要求。结合 `has_workflow`、`workflow_min_time` 映射 `hasWorkflow` |
| 预约 | `do_booking {room_key, subject, timeslots, detail, participants, is_periodic}`。标题映射 `subject`，`detail` 写入操作关联标记，参与人为空且仅提交一个时段 |
| 取消 | `modify_account_booking` 的 `booking_key` 为已确认的校方预订键，带 `delete: 1` |
| 对账 | `get_account_booking` 分页。新预约按操作标记、房间及原时段唯一匹配，取消按既有 `booking_key` 查询校方已取消记录 |

## Watch 规则与持久命中

下表路径仍位于 `/api/v1/personal/`。所有数据按成员隔离。Watch 的期望状态 `status` 为 `active`、`paused` 或 `stopped`，实测 `runnerState` 为 `running`、`device_offline`、`needs_consent` 或 `degraded`，并附 `runnerMessage` 与 `lastSyncAt`。

| 路径 | 请求与回执 |
|---|---|
| `POST watches/outlook` | `{idempotencyKey, title, folders?, senders?, subjectKeywords?, onlyUnread?, filterRubric?, deliveryMode?, digestTimeLocal?, cooldownMinutes?, quietHours?, expiresAt?}`，`201 {watch}` |
| `POST watches/x` | 用 `handles?` 与 `keywords?` 替代 Outlook 筛选字段，`201 {watch}` |
| `GET watches` | `{watches, nextOffset}`，支持 `limit` 1–20 与 `offset` |
| `PATCH watches/:id` | `expectedVersion` 加待修改字段，普通变更返回 `200 {watch}`，扩权返回 `202 {operationId, status: "awaiting_approval", expiresAt}` |
| `POST watches/:id/stop` | `{expectedVersion}`，`200 {watch}` |
| `GET watch-hits` | `{hits, nextOffset}`，支持 `watchId`、`hitId`、分页和 `includeSharedContent=true 或 false` |
| `POST watches/:id/report-hits` | `{watchVersion, leaseEpoch, hits}`，返回 `{acceptedHitIds, processedDedupKeys}` |
| `POST watches/:id/runner-state` | `{leaseEpoch, watchVersion?, runnerState, runnerMessage?, lastSyncAt?}`，返回 `{watch}` |
| `POST watches/:id/flush-digest` | 空对象，返回 `{delivered}`；仅投递已到期汇总 |

- 创建幂等键作用域为成员与来源，同键异内容返回 `409 idempotency_conflict`。目录默认 `Inbox`，发件人、主题及 X 关键词用字符串数组。Outlook 的正文读取默认关闭，后续允许用 `includeBody` 修改。投递模式默认 `instant`，`daily_digest` 默认北京时间 `18:00`。冷却支持 0–1440 分钟，静默时段用 `{start, end}` 或 `null`，时间为 `HH:MM`。过期时间为带时区的 RFC 3339 或 `null`。
- 修改和停止先核对 `expectedVersion`，版本不符返回 `409 version_conflict`。扩大邮件发件人范围、文件夹、主题或未读范围，开启正文预览或扩大 X 账号范围，会生成 `action: "watch_scope_expand"` 的冻结审批，包含 `watchId`、原版本与修改前后的范围。使用既有 Tray 设备确认流，确认时在同一事务中再次核对版本、应用变更、将操作置为 `applied` 并发布 `watch.updated`。生效的修改及停用递增版本和租约并清除旧汇总队列。
- Runner 三个 POST 入口需要独立 `X-MilkBird-Device-Confirmation`。正式上报在同一事务中检查启用与未过期状态、规则版本、租约及 `(watch_id, dedup_key)`。过期租约返回 `409 stale_watch_lease`。每个命中带 `dedupKey`（Outlook 用 `outlook:<msg_id>`）、`receivedAt`、可选 `from`、`subject`、`summary`、`whyMatched`、`actionBy` 和 `url`。即时投递发布只含元数据的 `watch.triggered`。每日汇总在下个本地投递时刻到期，投递前再次复核状态、版本和租约。
- 命中默认只返回 `title`、`receivedAt`、`source`、`url`、`watchId` 和 `hitId`。显式请求共享内容才附上截断文本 `from`、`subject`、`summary`、`whyMatched`、`actionBy` 和 `untrustedExternalContent: true`。停用清除未发汇总，历史命中仍可按 ID 查询。
