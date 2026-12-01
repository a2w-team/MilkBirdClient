use crate::session::Session;
use reqwest::blocking::{Client, RequestBuilder};
use reqwest::{Method, StatusCode, Url};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::error::Error;
use std::io::Read;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const MAX_RESPONSE: u64 = 2 * 1024 * 1024;
static CLIENT_MSG_SEQ: AtomicU64 = AtomicU64::new(1);

fn next_client_msg_id() -> String {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let seq = CLIENT_MSG_SEQ.fetch_add(1, Ordering::Relaxed);
    format!("tray-{nanos}-{seq}")
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Failure {
    pub code: String,
    pub message: String,
    #[serde(skip)]
    pub unauthorized: bool,
    #[serde(skip)]
    pub retryable: bool,
}

impl Failure {
    pub fn new(code: &str, message: &str) -> Self {
        Self {
            code: code.into(),
            message: message.into(),
            unauthorized: false,
            retryable: false,
        }
    }

    fn from_http(status: StatusCode, bytes: &[u8]) -> Self {
        let body = serde_json::from_slice::<Value>(bytes).unwrap_or(Value::Null);
        let error = body.get("error").unwrap_or(&body);
        let (code, message) = match status {
            StatusCode::UNAUTHORIZED => ("unauthorized", "登录凭据无效或已过期。"),
            StatusCode::FORBIDDEN => ("forbidden", "当前账号无法执行此操作。"),
            StatusCode::NOT_FOUND => ("not_found", "找不到这条记录。"),
            StatusCode::CONFLICT => ("conflict", "记录状态已变化，请刷新后重试。"),
            StatusCode::TOO_MANY_REQUESTS => ("rate_limited", "操作过于频繁，请稍后重试。"),
            _ if status.is_client_error() => ("invalid_request", "俱乐部拒绝了这次请求。"),
            _ => (
                "server_unavailable",
                "俱乐部暂时无法处理此请求，请稍后重试。",
            ),
        };
        let code = error
            .as_str()
            .or_else(|| error.get("code").and_then(Value::as_str))
            .or_else(|| body.get("code").and_then(Value::as_str))
            .unwrap_or(code);
        if status == StatusCode::CONFLICT && code == "demand_not_editable" {
            return Failure::new(code, "当前需求状态已不可修改。");
        }
        let message = match (status, code) {
            (StatusCode::CONFLICT, "active_demand_limit_reached") => {
                "最多可同时挂起 3 个需求，请先完成或撤回一个需求。"
            }
            (StatusCode::CONFLICT, "room_expired") => "这个临时群已到期。",
            (StatusCode::CONFLICT, "demand_not_open") => "这条需求已结束，无法继续接收回应。",
            (StatusCode::CONFLICT, "matching_authorization_required") => "请先确认本次匹配授权。",
            (StatusCode::BAD_REQUEST, "invalid_ranking_constraints") => {
                "预算上限须为非负整数人民币分。"
            }
            (StatusCode::CONFLICT, "demand_submission_withdrawn") => {
                "这次提交已撤回，请重新确认后发起新需求。"
            }
            (StatusCode::CONFLICT, "match_profile_changed") => {
                "画像已更新，请重新确认本次共享字段。"
            }
            (StatusCode::CONFLICT, "profile_conflict") => {
                "资料已更新，请比较当前值和你的编辑后选择。"
            }
            (StatusCode::CONFLICT, "modeling_consent_changed") => "建模授权已更新，请刷新后确认。",
            (StatusCode::CONFLICT, "inference_control_changed") => "推断设置已更新，请刷新后确认。",
            (StatusCode::CONFLICT, "inference_expires_before_demand") => {
                "选中的推断早于需求截止。请确认新的截止时间或共享范围。"
            }
            (StatusCode::CONFLICT, "response_feedback_changed") => "回应反馈已更新，请刷新后再操作。",
            (StatusCode::CONFLICT, "idempotency_conflict") => {
                "这次提交与原确认单不同，请重新确认后提交。"
            }
            _ => message,
        };
        let mut failure = Failure::new(
            code,
            error
                .get("message")
                .and_then(Value::as_str)
                .or_else(|| body.get("message").and_then(Value::as_str))
                .unwrap_or(message),
        );
        failure.unauthorized = status == StatusCode::UNAUTHORIZED;
        failure.retryable = status.is_server_error() || status == StatusCode::TOO_MANY_REQUESTS;
        failure
    }

    pub fn invalid_request() -> Self {
        Self::new("invalid_request", "请求格式有误。")
    }

    pub fn invalid_response() -> Self {
        Self::new("invalid_response", "俱乐部返回了无法读取的结果。")
    }

    pub fn session_changed() -> Self {
        Self::new("session_changed", "登录状态已变化。")
    }

    pub fn login_required() -> Self {
        Self::new(
            "not_logged_in",
            "请先在 MilkBird Tray 用 hkust-gz.edu.cn 校园邮箱登录。",
        )
    }

    pub fn confirmation_required() -> Self {
        Self::new("confirmation_required", "请先确认本次提交。")
    }

    pub fn session_io() -> Self {
        Self::new("session_io", "无法更新本机登录记录。")
    }
}

pub type ApiResult<T = Value> = Result<T, Failure>;

pub struct Api {
    base: Url,
    short: Client,
    long: Client,
}

#[derive(Debug, Deserialize, Serialize)]
pub struct Event {
    pub seq: u64,
    #[serde(rename = "type", alias = "kind")]
    pub kind: String,
    #[serde(default, alias = "payload")]
    pub data: Value,
}

#[derive(Deserialize)]
pub struct EventBatch {
    pub events: Vec<Event>,
    #[serde(rename = "lastSeq")]
    pub last_seq: u64,
}

impl Api {
    pub fn from_env() -> Result<Self, Box<dyn Error>> {
        let origin =
            std::env::var("MILKBIRD_API_ORIGIN").unwrap_or_else(|_| "http://127.0.0.1:8080".into());
        Self::new(&origin)
    }

    pub fn new(origin: &str) -> Result<Self, Box<dyn Error>> {
        let base = Url::parse(origin)?;
        let loopback = matches!(base.host_str(), Some("127.0.0.1" | "localhost" | "[::1]"));
        if !(base.scheme() == "https" || base.scheme() == "http" && loopback)
            || base.path() != "/"
            || base.query().is_some()
            || base.fragment().is_some()
            || !base.username().is_empty()
            || base.password().is_some()
        {
            return Err(
                "MILKBIRD_API_ORIGIN must be an HTTPS origin or loopback HTTP origin".into(),
            );
        }
        let client = |seconds| {
            Client::builder()
                .timeout(Duration::from_secs(seconds))
                .redirect(reqwest::redirect::Policy::none())
                .no_proxy()
                .build()
        };
        Ok(Self {
            base,
            short: client(5)?,
            long: client(35)?,
        })
    }

    pub fn origin(&self) -> &str {
        self.base.as_str().trim_end_matches('/')
    }

    fn url(&self, path: &[&str]) -> ApiResult<Url> {
        if path.iter().any(|part| matches!(*part, "" | "." | "..")) {
            return Err(Failure::invalid_request());
        }
        let mut url = self.base.clone();
        url.path_segments_mut()
            .expect("HTTP origin")
            .extend(["api", "v1"])
            .extend(path.iter().copied());
        Ok(url)
    }

    fn send(request: RequestBuilder, token: Option<&str>) -> ApiResult {
        let request = if let Some(token) = token {
            request.bearer_auth(token)
        } else {
            request
        };
        let response = request.send().map_err(|_| {
            let mut error = Failure::new("server_unavailable", "暂时无法连接俱乐部，请稍后重试。");
            error.retryable = true;
            error
        })?;
        let status = response.status();
        let mut bytes = Vec::new();
        let read = response.take(MAX_RESPONSE + 1).read_to_end(&mut bytes);
        if read.is_err() || bytes.len() as u64 > MAX_RESPONSE {
            if status.is_success() {
                return Err(Failure::invalid_response());
            }
            bytes.clear();
        }
        if status.is_success() {
            return if status == StatusCode::NO_CONTENT || bytes.is_empty() {
                Ok(json!({}))
            } else {
                let value: Value =
                    serde_json::from_slice(&bytes).map_err(|_| Failure::invalid_response())?;
                if !value.is_object() {
                    return Err(Failure::invalid_response());
                }
                Ok(value)
            };
        }
        Err(Failure::from_http(status, &bytes))
    }

    fn get(&self, path: &[&str], query: &[(&str, &str)], token: &str) -> ApiResult {
        Self::send(self.short.get(self.url(path)?).query(query), Some(token))
    }

    fn write(
        &self,
        method: Method,
        path: &[&str],
        body: Option<&Value>,
        token: Option<&str>,
    ) -> ApiResult {
        let mut request = self.short.request(method, self.url(path)?);
        if let Some(body) = body {
            request = request.json(body);
        }
        Self::send(request, token)
    }

    pub fn request_code(&self, email: &str) -> ApiResult {
        self.write(
            Method::POST,
            &["auth", "email", "code"],
            Some(&json!({ "email": email })),
            None,
        )
    }

    pub fn verify_code(
        &self,
        email: &str,
        code: &str,
        display_name: Option<&str>,
    ) -> ApiResult<Session> {
        let mut body = json!({ "email": email, "code": code });
        if let Some(display_name) = display_name {
            body["displayName"] = json!(display_name);
        }
        let result = self.write(
            Method::POST,
            &["auth", "email", "verify"],
            Some(&body),
            None,
        )?;
        let session: Session =
            serde_json::from_value(result).map_err(|_| Failure::invalid_response())?;
        if !session.is_valid() {
            return Err(Failure::invalid_response());
        }
        Ok(session)
    }

    pub fn me(&self, token: &str) -> ApiResult {
        self.get(&["me"], &[], token)
    }

    pub fn logout(&self, token: &str) -> ApiResult {
        self.write(Method::POST, &["auth", "logout"], None, Some(token))
    }

    pub fn submit_demand(&self, token: &str, body: &Value) -> ApiResult {
        self.write(Method::POST, &["demands"], Some(body), Some(token))
    }

    pub fn withdraw_submission(&self, token: &str, key: &str) -> ApiResult {
        self.write(
            Method::POST,
            &["demands", "withdraw-submission"],
            Some(&json!({ "idempotencyKey": key })),
            Some(token),
        )
    }

    pub fn update_demand(&self, token: &str, id: &str, body: &Value) -> ApiResult {
        self.write(Method::PATCH, &["demands", id], Some(body), Some(token))
    }

    pub fn list_demand_revisions(&self, token: &str, id: &str) -> ApiResult {
        self.get(&["demands", id, "revisions"], &[], token)
    }

    pub fn list_demands(&self, token: &str, status: Option<&str>) -> ApiResult {
        let query = status.map(|status| [("status", status)]);
        self.get(
            &["demands"],
            query.as_ref().map_or(&[], |query| query.as_slice()),
            token,
        )
    }

    pub fn get_demand(&self, token: &str, id: &str) -> ApiResult {
        self.get(&["demands", id], &[], token)
    }

    pub fn rank_demand(&self, token: &str, id: &str) -> ApiResult {
        self.get(&["demands", id, "candidates"], &[], token)
    }

    pub fn get_recommendation(&self, token: &str, id: &str) -> ApiResult {
        self.get(&["demands", id, "recommendation"], &[], token)
    }

    pub fn recheck_recommendation(&self, token: &str, id: &str) -> ApiResult {
        self.write(
            Method::POST,
            &["demands", id, "recommendation", "recheck"],
            None,
            Some(token),
        )
    }

    pub fn cancel_demand(&self, token: &str, id: &str) -> ApiResult {
        self.write(Method::POST, &["demands", id, "cancel"], None, Some(token))
    }

    pub fn complete_demand(&self, token: &str, id: &str) -> ApiResult {
        self.write(
            Method::POST,
            &["demands", id, "complete"],
            None,
            Some(token),
        )
    }

    pub fn list_demand_responses(&self, token: &str, demand_id: &str) -> ApiResult {
        self.get(&["demands", demand_id, "responses"], &[], token)
    }

    pub fn feedback_response(
        &self,
        token: &str,
        response_id: &str,
        feedback: &str,
        expected_updated_at: Option<&str>,
    ) -> ApiResult {
        let mut body = json!({ "feedback": feedback });
        if let Some(stamp) = expected_updated_at {
            body["expectedUpdatedAt"] = json!(stamp);
        }
        self.write(
            Method::POST,
            &["responses", response_id, "feedback"],
            Some(&body),
            Some(token),
        )
    }

    pub fn list_matches(&self, token: &str) -> ApiResult {
        self.get(&["matches"], &[], token)
    }

    pub fn respond_match(&self, token: &str, id: &str, decision: &str) -> ApiResult {
        self.write(
            Method::POST,
            &["matches", id, "respond"],
            Some(&json!({ "decision": decision })),
            Some(token),
        )
    }

    pub fn events(&self, token: &str, after: u64) -> ApiResult<EventBatch> {
        let url = self.url(&["events"])?;
        let request = self.long.get(url).query(&[("after", after), ("wait", 25)]);
        let result = Self::send(request, Some(token))?;
        serde_json::from_value(result).map_err(|_| Failure::invalid_response())
    }

    pub fn find_meeting_rooms(&self, token: &str, payload: &Value) -> ApiResult {
        self.write(
            Method::POST,
            &["personal", "meeting-rooms", "search"],
            Some(payload),
            Some(token),
        )
    }

    pub fn book_meeting_room(&self, token: &str, payload: &Value) -> ApiResult {
        self.write(
            Method::POST,
            &["personal", "meeting-bookings"],
            Some(payload),
            Some(token),
        )
    }

    pub fn cancel_meeting_room(&self, token: &str, id: &str, payload: &Value) -> ApiResult {
        self.write(
            Method::POST,
            &["personal", "meeting-bookings", id, "cancel"],
            Some(payload),
            Some(token),
        )
    }

    pub fn get_operation(&self, token: &str, id: &str) -> ApiResult {
        self.get(&["personal", "operations", id], &[], token)
    }

    pub fn create_watch(&self, token: &str, source: &str, body: &Value) -> ApiResult {
        self.write(
            Method::POST,
            &["personal", "watches", source],
            Some(body),
            Some(token),
        )
    }

    pub fn update_watch(&self, token: &str, id: &str, body: &Value) -> ApiResult {
        self.write(
            Method::PATCH,
            &["personal", "watches", id],
            Some(body),
            Some(token),
        )
    }

    pub fn stop_watch(&self, token: &str, id: &str, body: &Value) -> ApiResult {
        self.write(
            Method::POST,
            &["personal", "watches", id, "stop"],
            Some(body),
            Some(token),
        )
    }

    pub fn watch_query(&self, token: &str, hits: bool, body: &Value) -> ApiResult {
        let endpoint = if hits { "watch-hits" } else { "watches" };
        let mut query = Vec::new();
        for (key, value) in body.as_object().ok_or_else(Failure::invalid_request)? {
            let value = match key.as_str() {
                "watchId" | "hitId" if hits => value
                    .as_str()
                    .filter(|id| !id.is_empty())
                    .map(str::to_owned),
                "includeSharedContent" if hits => value.as_bool().map(|flag| flag.to_string()),
                "limit" | "offset" => value.as_u64().map(|number| number.to_string()),
                _ => None,
            }
            .ok_or_else(Failure::invalid_request)?;
            query.push((key.as_str(), value));
        }
        let request = self
            .short
            .get(self.url(&["personal", endpoint])?)
            .query(&query);
        Self::send(request, Some(token))
    }

    pub fn watch_inbox(&self, token: &str) -> ApiResult<(Value, Value)> {
        let mut watches = Vec::new();
        let mut offset = 0;
        loop {
            let page = match self.watch_query(token, false, &json!({"offset": offset, "limit": 20}))
            {
                Err(error) if offset == 0 && error.code == "not_found" => {
                    return Ok((json!([]), json!([])));
                }
                result => result?,
            };
            watches.extend(
                page["watches"]
                    .as_array()
                    .ok_or_else(Failure::invalid_response)?
                    .iter()
                    .cloned(),
            );
            let Some(next_offset) = page["nextOffset"].as_u64() else {
                break;
            };
            if next_offset <= offset {
                return Err(Failure::invalid_response());
            }
            offset = next_offset;
        }
        let mut hits = self.watch_query(
            token,
            true,
            &json!({"includeSharedContent": true, "limit": 20}),
        )?;
        Ok((json!(watches), hits["hits"].take()))
    }

    pub fn personal_approvals(&self, token: &str) -> ApiResult<Vec<Value>> {
        let mut result = self.get(&["personal", "approvals"], &[], token)?;
        serde_json::from_value(result["approvals"].take()).map_err(|_| Failure::invalid_response())
    }

    pub fn decide_personal_approval(
        &self,
        token: &str,
        secret: Option<&str>,
        id: &str,
        confirm: bool,
        proof: &Value,
    ) -> ApiResult {
        let secret = secret
            .filter(|_| {
                matches!(
                    self.base.host_str(),
                    Some("127.0.0.1" | "localhost" | "[::1]")
                )
            })
            .ok_or_else(Failure::confirmation_required)?;
        let decision = if confirm { "confirm" } else { "reject" };
        let request = self
            .short
            .post(self.url(&["personal", "approvals", id, decision])?)
            .header("X-MilkBird-Device-Confirmation", secret)
            .json(proof);
        Self::send(request, Some(token))
    }

    pub fn list_rooms(&self, token: &str) -> ApiResult {
        self.get(&["rooms"], &[], token)
    }

    pub fn list_room_messages(&self, token: &str, id: &str, after: u64) -> ApiResult {
        self.get(
            &["rooms", id, "messages"],
            &[("after", &after.to_string())],
            token,
        )
    }

    pub fn send_room_message(&self, token: &str, id: &str, text: &str) -> ApiResult {
        self.write(
            Method::POST,
            &["rooms", id, "messages"],
            Some(&json!({ "clientMsgId": next_client_msg_id(), "body": text })),
            Some(token),
        )
    }

    pub fn leave_room(&self, token: &str, id: &str) -> ApiResult {
        self.write(Method::POST, &["rooms", id, "leave"], None, Some(token))
    }

    pub fn vote_room_retention(&self, token: &str, room_id: &str, keep: bool) -> ApiResult {
        self.write(
            Method::POST,
            &["rooms", room_id, "retention-vote"],
            Some(&json!({ "keep": keep })),
            Some(token),
        )
    }

    pub fn sync_local_profile(&self, token: &str, body: &Value) -> ApiResult {
        self.write(Method::PUT, &["profile", "local"], Some(body), Some(token))
    }

    pub fn edit_profile_fields(&self, token: &str, body: &Value) -> ApiResult {
        self.write(Method::PATCH, &["profile", "local"], Some(body), Some(token))
    }

    pub fn get_profile(&self, token: &str) -> ApiResult {
        self.get(&["profile"], &[], token)
    }

    pub fn set_modeling_consent(&self, token: &str, body: &Value) -> ApiResult {
        self.write(Method::PATCH, &["profile", "modeling"], Some(body), Some(token))
    }

    pub fn set_inference_control(&self, token: &str, body: &Value) -> ApiResult {
        self.write(Method::PATCH, &["profile", "inferences"], Some(body), Some(token))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserves_v2_conflict_codes_and_uses_specific_messages() {
        let limit = Failure::from_http(
            StatusCode::CONFLICT,
            br#"{"error":"active_demand_limit_reached"}"#,
        );
        assert_eq!(limit.code, "active_demand_limit_reached");
        assert!(limit.message.contains("3 个需求"));
        assert!(!limit.unauthorized);

        let expired = Failure::from_http(
            StatusCode::CONFLICT,
            br#"{"error":{"code":"room_expired"}}"#,
        );
        assert_eq!(expired.code, "room_expired");
        assert_eq!(expired.message, "这个临时群已到期。");
        assert!(!expired.unauthorized);
    }

    #[test]
    fn endpoint_keeps_ids_in_one_path_segment() {
        let api = Api::new("http://127.0.0.1:8080").unwrap();
        let url = api.url(&["rooms", "a/b?c", "messages"]).unwrap();
        assert_eq!(
            url.as_str(),
            "http://127.0.0.1:8080/api/v1/rooms/a%2Fb%3Fc/messages"
        );
        assert!(api.url(&["rooms", "..", "messages"]).is_err());
    }

    #[test]
    fn event_batch_preserves_cursor_after_suppressed_deliveries() {
        let batch: EventBatch = serde_json::from_str(r#"{"events":[],"lastSeq":42}"#).unwrap();
        assert!(batch.events.is_empty());
        assert_eq!(batch.last_seq, 42);
    }

    #[test]
    fn demand_not_editable_preserves_code_and_uses_tray_message() {
        let failure = Failure::from_http(
            StatusCode::CONFLICT,
            br#"{"error":{"code":"demand_not_editable","message":"Demand is closed"}}"#,
        );
        assert_eq!(failure.code, "demand_not_editable");
        assert_eq!(failure.message, "当前需求状态已不可修改。");
        assert!(!failure.unauthorized);
    }
}
