use crate::api::{ApiResult, Failure};
use crate::hub::{Hub, Target};
use crate::session::ensure_private_dir;
use serde::Deserialize;
use serde_json::{Value, json};
use std::error::Error;
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::Shutdown;
use std::os::unix::fs::{FileTypeExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, mpsc};
use std::time::Duration;

const MAX_FRAME: u64 = 32 * 1024;
const WORKERS: usize = 4;
const WAITING: usize = 4;
const IO_TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ToolFrame {
    version: u8,
    action: String,
    #[serde(default, rename = "expectedMemberId", deserialize_with = "member_id")]
    expected_member_id: Option<String>,
    payload: serde_json::Map<String, Value>,
}

fn member_id<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<String>, D::Error> {
    String::deserialize(deserializer).map(Some)
}

fn parse(line: &[u8]) -> ApiResult<ToolFrame> {
    if line.len() as u64 > MAX_FRAME
        || line.last() != Some(&b'\n')
        || line.iter().find(|byte| !byte.is_ascii_whitespace()) != Some(&b'{')
    {
        return Err(Failure::invalid_request());
    }
    let frame: ToolFrame = serde_json::from_slice(line).map_err(|_| Failure::invalid_request())?;
    if frame.version != 1 {
        return Err(Failure::new(
            "unsupported_version",
            "工具协议版本不受支持。",
        ));
    }
    Ok(frame)
}

fn optional_string<'a>(payload: &'a Value, field: &str) -> ApiResult<Option<&'a str>> {
    match payload.get(field) {
        None => Ok(None),
        Some(value) => value
            .as_str()
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .map(Some)
            .ok_or_else(Failure::invalid_request),
    }
}

fn required_string<'a>(payload: &'a Value, field: &str) -> ApiResult<&'a str> {
    optional_string(payload, field)?.ok_or_else(Failure::invalid_request)
}

fn dispatch(hub: &Hub, action: &str, mut payload: Value, expected: Option<&str>) -> ApiResult {
    let nested = optional_string(&payload, "expectedMemberId")?.map(str::to_owned);
    let expected = expected.map(str::trim);
    if expected
        .is_some_and(|id| id.is_empty() || nested.as_deref().is_some_and(|nested| id != nested))
    {
        return Err(Failure::invalid_request());
    }
    if nested.is_some() {
        payload
            .as_object_mut()
            .expect("tool payload")
            .remove("expectedMemberId");
    }
    let expected = expected.or(nested.as_deref());
    if expected.is_none()
        && matches!(
            action,
            "get_personal_memory"
                | "update_personal_memory"
                | "watch_outlook_mail"
                | "watch_x_posts"
                | "list_watches"
                | "update_watch"
                | "stop_watch"
                | "get_watch_hits"
        )
    {
        return Err(Failure::invalid_request());
    }
    hub.with_tool_member(expected, || dispatch_action(hub, action, payload))
}

fn dispatch_action(hub: &Hub, action: &str, mut payload: Value) -> ApiResult {
    match action {
        "status" => Ok(hub.status()),
        "get_personal_memory" => {
            if !payload.as_object().expect("tool payload").is_empty() {
                return Err(Failure::invalid_request());
            }
            hub.personal_memory(None)
        }
        "update_personal_memory" => hub.personal_memory(Some(&payload)),
        "watch_outlook_mail" => {
            hub.with_api(|api, token| api.create_watch(token, "outlook", &payload))
        }
        "watch_x_posts" => hub.with_api(|api, token| api.create_watch(token, "x", &payload)),
        "list_watches" => hub.with_api(|api, token| api.watch_query(token, false, &payload)),
        "get_watch_hits" => hub.with_api(|api, token| api.watch_query(token, true, &payload)),
        "update_watch" | "stop_watch" => {
            let id = required_string(&payload, "watchId")?.to_owned();
            payload
                .as_object_mut()
                .expect("tool payload")
                .remove("watchId");
            hub.with_api(|api, token| {
                if action == "update_watch" {
                    api.update_watch(token, &id, &payload)
                } else {
                    api.stop_watch(token, &id, &payload)
                }
            })
        }
        "find_meeting_rooms" => hub.with_api(|api, token| api.find_meeting_rooms(token, &payload)),
        "book_meeting_room" => hub.with_api(|api, token| api.book_meeting_room(token, &payload)),
        "cancel_meeting_room" => {
            let id = required_string(&payload, "bookingId")?.to_owned();
            payload
                .as_object_mut()
                .expect("tool payload")
                .remove("bookingId");
            hub.with_api(|api, token| api.cancel_meeting_room(token, &id, &payload))
        }
        "get_operation" => {
            let id = required_string(&payload, "operationId")?;
            hub.with_api(|api, token| api.get_operation(token, id))
        }
        "submit_demand" => hub.submit_demand(payload),
        "list_submissions" => hub.list_submissions(),
        "withdraw_submission" => {
            hub.withdraw_submission(required_string(&payload, "idempotencyKey")?)
        }
        "update_demand" => {
            let demand_id = required_string(&payload, "demandId")?.to_owned();
            hub.update_demand(&demand_id, payload)
        }
        "list_demands" => {
            let status = optional_string(&payload, "status")?;
            hub.with_api(|api, token| api.list_demands(token, status))
        }
        "get_demand" => {
            let demand_id = required_string(&payload, "demandId")?;
            hub.with_api(|api, token| api.get_demand(token, demand_id))
        }
        "rank_demand" => {
            let demand_id = required_string(&payload, "demandId")?;
            hub.with_api(|api, token| api.rank_demand(token, demand_id))
        }
        "get_recommendation" => {
            let demand_id = required_string(&payload, "demandId")?;
            hub.with_api(|api, token| api.get_recommendation(token, demand_id))
        }
        "recheck_recommendation" => {
            let demand_id = required_string(&payload, "demandId")?;
            hub.with_api(|api, token| api.recheck_recommendation(token, demand_id))
        }
        "cancel_demand" => hub.cancel_demand(required_string(&payload, "demandId")?),
        "complete_demand" => hub.complete_demand(required_string(&payload, "demandId")?),
        "list_demand_revisions" => {
            let demand_id = required_string(&payload, "demandId")?;
            hub.with_api(|api, token| api.list_demand_revisions(token, demand_id))
        }
        "list_demand_responses" => {
            let demand_id = required_string(&payload, "demandId")?;
            hub.with_api(|api, token| api.list_demand_responses(token, demand_id))
        }
        "list_matches" => hub.with_api(|api, token| api.list_matches(token)),
        "respond_match" => hub.respond_match(
            required_string(&payload, "matchId")?,
            required_string(&payload, "decision")?,
        ),
        "list_rooms" => hub.with_api(|api, token| api.list_rooms(token)),
        "open_room" => hub.open_room(
            required_string(&payload, "roomId")?.into(),
            optional_string(&payload, "demandId")?.map(str::to_owned),
        ),
        "vote_room_retention" => hub.vote_room_retention(
            required_string(&payload, "roomId")?,
            payload["keep"]
                .as_bool()
                .ok_or_else(Failure::invalid_request)?,
        ),
        "notify" => hub.notify(
            required_string(&payload, "title")?,
            required_string(&payload, "body")?,
            Target {
                demand_id: optional_string(&payload, "demandId")?.map(str::to_owned),
                match_id: optional_string(&payload, "matchId")?.map(str::to_owned),
                room_id: optional_string(&payload, "roomId")?.map(str::to_owned),
            },
        ),
        "sync_local_profile" => {
            for (field, value) in payload.as_object().ok_or_else(Failure::invalid_request)? {
                let valid = match field.as_str() {
                    "campus" | "bio" => value.is_string(),
                    "preferences" => value.is_object(),
                    _ => false,
                };
                if !valid {
                    return Err(Failure::invalid_request());
                }
            }
            hub.sync_local_profile(&payload)
        }
        "edit_profile_fields" => {
            if payload["confirmed"] != true {
                return Err(Failure::confirmation_required());
            }
            let mut body = payload;
            body.as_object_mut()
                .expect("confirmed field implies object")
                .remove("confirmed");
            hub.edit_profile_fields(body)
        }
        "get_profile" => hub.get_profile(),
        "set_modeling_consent" => {
            if payload["confirmed"] != true {
                return Err(Failure::confirmation_required());
            }
            let mut body = payload;
            body.as_object_mut()
                .expect("confirmed field implies object")
                .remove("confirmed");
            hub.set_modeling_consent(&body)
        }
        "profile_sync_status" => hub.profile_sync_status(),
        "save_profile_draft" => hub.save_profile_draft(payload["changes"].clone()),
        "discard_profile_draft" => hub.discard_profile_draft(),
        "discard_failed_profile_edit" => {
            hub.discard_failed_profile_edit(required_string(&payload, "mutationId")?)
        }
        _ => Err(Failure::new("unknown_action", "未知的托盘操作。")),
    }
}

fn tool_error(error: Failure) -> Value {
    json!({ "ok": false, "code": error.code, "message": error.message })
}

fn serve(stream: &mut UnixStream, hub: &Hub) -> io::Result<()> {
    let mut line = Vec::new();
    let mut reader = BufReader::new((&*stream).take(MAX_FRAME + 1));
    reader.read_until(b'\n', &mut line)?;

    let response = parse(&line).and_then(|frame| {
        let data = dispatch(
            hub,
            &frame.action,
            Value::Object(frame.payload),
            frame.expected_member_id.as_deref(),
        )?;
        Ok(json!({ "ok": true, "action": frame.action, "data": data }))
    });
    write_response(stream, response.unwrap_or_else(tool_error))
}

fn write_response(stream: &mut UnixStream, response: Value) -> io::Result<()> {
    let mut encoded = serde_json::to_vec(&response)?;
    if encoded.len() as u64 >= MAX_FRAME {
        encoded = serde_json::to_vec(&tool_error(Failure::new(
            "response_too_large",
            "结果超过托盘工具的大小上限。",
        )))?;
    }
    encoded.push(b'\n');
    stream.write_all(&encoded)
}

pub struct Bridge {
    listener: UnixListener,
    path: PathBuf,
    _lock: File,
}

impl Drop for Bridge {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

impl Bridge {
    pub fn bind(dir: &Path) -> Result<Self, Box<dyn Error>> {
        ensure_private_dir(dir)?;
        let lock = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .open(dir.join("tray.lock"))?;
        lock.try_lock()?;
        let path = dir.join("tray.sock");
        match fs::symlink_metadata(&path) {
            Ok(meta) if meta.file_type().is_socket() => fs::remove_file(&path)?,
            Ok(_) => return Err("tray.sock exists and is not a socket".into()),
            Err(err) if err.kind() == io::ErrorKind::NotFound => {}
            Err(err) => return Err(err.into()),
        }
        let listener = UnixListener::bind(&path)?;
        let bridge = Self {
            listener,
            path,
            _lock: lock,
        };
        fs::set_permissions(&bridge.path, fs::Permissions::from_mode(0o600))?;
        Ok(bridge)
    }

    pub fn start(self, hub: Arc<Hub>) -> io::Result<()> {
        let workers = Workers::start(move |mut stream| {
            let _ = serve(&mut stream, &hub);
        })?;
        std::thread::Builder::new()
            .name("tray-bridge".into())
            .spawn(move || {
                for stream in self.listener.incoming() {
                    let Ok(stream) = stream else { break };
                    if !workers.offer(stream) {
                        break;
                    }
                }
                drop(self);
            })?;
        Ok(())
    }
}

struct Workers(mpsc::SyncSender<UnixStream>);

impl Workers {
    fn start(handle: impl Fn(UnixStream) + Send + Sync + 'static) -> io::Result<Self> {
        let (pending, wait) = mpsc::sync_channel(WAITING);
        let wait = Arc::new(Mutex::new(wait));
        let handle = Arc::new(handle);
        for worker in 0..WORKERS {
            let (handle, wait) = (Arc::clone(&handle), Arc::clone(&wait));
            std::thread::Builder::new()
                .name(format!("tray-bridge-{worker}"))
                .spawn(move || {
                    loop {
                        let stream = wait.lock().expect("bridge queue").recv();
                        let Ok(stream) = stream else { break };
                        handle(stream);
                    }
                })?;
        }
        Ok(Self(pending))
    }

    fn offer(&self, stream: UnixStream) -> bool {
        if stream.set_read_timeout(Some(IO_TIMEOUT)).is_err()
            || stream.set_write_timeout(Some(IO_TIMEOUT)).is_err()
        {
            return true;
        }
        match self.0.try_send(stream) {
            Ok(()) => true,
            Err(mpsc::TrySendError::Full(mut stream)) => {
                let _ = write_response(
                    &mut stream,
                    tool_error(Failure::new("tray_busy", "托盘工具队列已满，请稍后重试。")),
                );
                let _ = stream.shutdown(Shutdown::Write);
                true
            }
            Err(mpsc::TrySendError::Disconnected(_)) => false,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::Api;
    use crate::outbox::Outbox;
    use crate::session::{Member, Session, SessionStore, tests::TestDir};

    fn logged_out_hub(dir: &TestDir) -> Hub {
        let session = SessionStore::open(dir.path()).unwrap();
        let api = Api::new("http://127.0.0.1:1").unwrap();
        Hub::new(api, session, Outbox::open(dir.path()).unwrap(), |_| {
            panic!("request cannot update UI")
        })
    }

    fn reply(hub: &Hub, request: &[u8]) -> Value {
        let (mut client, mut server) = UnixStream::pair().unwrap();
        client.write_all(request).unwrap();
        client.shutdown(Shutdown::Write).unwrap();
        serve(&mut server, hub).unwrap();
        drop(server);
        let mut response = Vec::new();
        client.read_to_end(&mut response).unwrap();
        assert_eq!(response.last(), Some(&b'\n'));
        serde_json::from_slice(&response).unwrap()
    }

    fn test_session(id: &str) -> Session {
        Session {
            token: "token".into(),
            member: Member {
                id: id.into(),
                email: format!("{id}@hkust-gz.edu.cn"),
                display_name: id.into(),
            },
        }
    }

    #[test]
    fn expected_member_is_checked_in_both_locations_before_dispatch() {
        let dir = TestDir::new();
        let store = SessionStore::open(dir.path()).unwrap();
        store.set(test_session("new-account")).unwrap();
        let hub = Hub::new(
            Api::new("http://127.0.0.1:1").unwrap(),
            store,
            Outbox::open(dir.path()).unwrap(),
            |_| panic!("unexpected UI update"),
        );
        let invoke = |frame: Value| reply(&hub, format!("{frame}\n").as_bytes());
        assert_eq!(
            invoke(json!({"version": 1, "action": "status", "payload": {},
            "expectedMemberId": "old-account"}))["code"],
            "session_changed"
        );
        assert_eq!(
            invoke(json!({"version": 1, "action": "get_operation",
            "payload": {"operationId": "old-id", "expectedMemberId": "old-account"}}))["code"],
            "session_changed"
        );
        assert_eq!(
            invoke(json!({"version": 1, "action": "status",
            "payload": {"expectedMemberId": "new-account"}}))["data"]["member"]["id"],
            "new-account"
        );
        assert_eq!(
            invoke(
                json!({"version": 1, "action": "status", "expectedMemberId": "other",
            "payload": {"expectedMemberId": "new-account"}})
            )["code"],
            "invalid_request"
        );
        for action in [
            "confirm_approval",
            "reject_approval",
            "list_personal_approvals",
        ] {
            assert_eq!(
                invoke(json!({"version": 1, "action": action, "payload": {}}))["code"],
                "unknown_action"
            );
        }
    }

    #[test]
    fn personal_memory_requires_the_bound_member_after_switching_accounts() {
        let dir = TestDir::new();
        let hub_for = |id| {
            let store = SessionStore::open(dir.path()).unwrap();
            store.set(test_session(id)).unwrap();
            Hub::new(
                Api::new("http://127.0.0.1:1").unwrap(),
                store,
                Outbox::open(dir.path()).unwrap(),
                |_| panic!("local memory must not emit a Hub update"),
            )
        };
        let call = |hub: &Hub, action: &str, member: &str, payload: Value| {
            let frame = json!({"version": 1, "action": action, "expectedMemberId": member, "payload": payload});
            reply(hub, format!("{frame}\n").as_bytes())
        };
        let alice = hub_for("alice");
        let written = call(
            &alice,
            "update_personal_memory",
            "alice",
            json!({"homeBuilding": "E1"}),
        );
        assert_eq!(written["data"]["homeBuilding"], "E1");
        drop(alice);

        let bob = hub_for("bob");
        let unbound = b"{\"version\":1,\"action\":\"get_personal_memory\",\"payload\":{}}\n";
        assert_eq!(reply(&bob, unbound)["code"], "invalid_request");
        assert_eq!(
            call(&bob, "get_personal_memory", "alice", json!({}))["code"],
            "session_changed"
        );
        assert_eq!(
            call(
                &bob,
                "update_personal_memory",
                "alice",
                json!({"homeBuilding": "W3"})
            )["code"],
            "session_changed"
        );
        assert_eq!(
            call(&bob, "get_personal_memory", "bob", json!({}))["data"]["homeBuilding"],
            ""
        );
        drop(bob);
        let alice = hub_for("alice");
        assert_eq!(
            call(&alice, "get_personal_memory", "alice", json!({}))["data"],
            written["data"]
        );
    }

    #[test]
    fn watch_actions_require_the_current_member_and_hide_runner_actions() {
        let dir = TestDir::new();
        let store = SessionStore::open(dir.path()).unwrap();
        store.set(test_session("new")).unwrap();
        let hub = Hub::new(
            Api::new("http://127.0.0.1:1").unwrap(),
            store,
            Outbox::open(dir.path()).unwrap(),
            |_| {},
        );
        let invoke = |frame: Value| reply(&hub, format!("{frame}\n").as_bytes());
        for action in [
            "watch_outlook_mail",
            "watch_x_posts",
            "list_watches",
            "update_watch",
            "stop_watch",
            "get_watch_hits",
        ] {
            assert_eq!(
                invoke(json!({"version": 1, "action": action, "payload": {}}))["code"],
                "invalid_request"
            );
            assert_eq!(
                invoke(
                    json!({"version": 1, "action": action, "expectedMemberId": "old", "payload": {}})
                )["code"],
                "session_changed"
            );
        }
        for action in [
            "report_watch_hits",
            "watch_runner_state",
            "flush_watch_digest",
        ] {
            assert_eq!(
                invoke(json!({"version": 1, "action": action, "payload": {}}))["code"],
                "unknown_action"
            );
        }
    }

    #[test]
    fn four_bridge_workers_and_bounded_waiting_queue() {
        let dir = TestDir::new();
        let hub = logged_out_hub(&dir);
        let (accepted, next) = mpsc::channel();
        let workers = Workers::start(move |mut stream| {
            let mut hold = [0];
            stream.read_exact(&mut hold).unwrap();
            if hold[0] != 0 {
                let (release, wait) = mpsc::channel();
                accepted.send(release).unwrap();
                wait.recv_timeout(Duration::from_secs(2)).unwrap();
            }
            serve(&mut stream, &hub).unwrap();
        })
        .unwrap();
        let connect = |hold| {
            let (mut client, server) = UnixStream::pair().unwrap();
            client
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            client.write_all(&[hold]).unwrap();
            client
                .write_all(b"{\"version\":1,\"action\":\"status\",\"payload\":{}}\n")
                .unwrap();
            assert!(workers.offer(server));
            client
        };
        let read = |stream| {
            let mut line = String::new();
            BufReader::new(stream).read_line(&mut line).unwrap();
            serde_json::from_str::<Value>(&line).unwrap()
        };
        let mut active: Vec<_> = (0..WORKERS - 1).map(|_| connect(1)).collect();
        let mut releases: Vec<_> = (0..WORKERS - 1)
            .map(|_| next.recv_timeout(Duration::from_secs(2)).unwrap())
            .collect();
        // A fast tool can overtake three slow calls.
        assert_eq!(read(connect(0))["ok"], true);
        active.push(connect(1));
        releases.push(next.recv_timeout(Duration::from_secs(2)).unwrap());
        let waiting: Vec<_> = (0..WAITING).map(|_| connect(0)).collect();
        assert_eq!(read(connect(0))["code"], "tray_busy");
        for release in releases {
            release.send(()).unwrap();
        }
        for stream in active.into_iter().chain(waiting) {
            assert_eq!(read(stream)["ok"], true);
        }
    }

    // Python runs this fixture as a separate process so it tests the production bridge and
    // event loop without a window server. Stdin is only available in the Rust test binary.
    #[test]
    #[ignore = "launched by apps/mcp/tests/test_slice1a_e2e.py"]
    fn slice1a_bridge_fixture() {
        let dir = crate::session::directory().unwrap();
        let bridge = Bridge::bind(&dir).unwrap();
        let hub = Arc::new(Hub::new(
            Api::from_env().unwrap(),
            SessionStore::open(&dir).unwrap(),
            Outbox::open(&dir).unwrap(),
            |_| {},
        ));
        bridge.start(Arc::clone(&hub)).unwrap();
        Arc::clone(&hub).start_events().unwrap();
        println!("SLICE1A READY");
        for line in io::stdin().lock().lines() {
            let cmd: Value = serde_json::from_str(&line.unwrap()).unwrap();
            let action = cmd["action"].as_str().unwrap();
            let outcome = match action {
                "login" => {
                    let email = cmd["email"].as_str().unwrap();
                    hub.request_code(email)
                        .and_then(|_| hub.verify_code(email, "123456", None))
                        .map(|member| json!(member))
                }
                "logout" => hub.logout(),
                "list" => hub.list_personal_approvals(cmd["memberId"].as_str().unwrap()),
                "confirm" | "reject" => hub.decide_personal_approval(
                    cmd["memberId"].as_str().unwrap(),
                    cmd["approvalId"].as_str().unwrap(),
                    action == "confirm",
                    &cmd["proof"],
                ),
                _ => panic!("unknown fixture action"),
            };
            println!("SLICE1A {}", outcome.unwrap_or_else(tool_error));
        }
    }

    #[test]
    fn invalid_and_legacy_frames_return_tool_errors() {
        let dir = TestDir::new();
        let hub = logged_out_hub(&dir);
        let invalid_frames: &[&[u8]] = &[
            b"{\"version\":1,\"confirmed\":true,\"query\":{\"campus\":\"East\",\"topic\":\"Exams\"}}\n",
            b"not JSON\n",
            b"[1,\"status\",{}]\n",
            b"{\"version\":1,\"action\":\"status\"}\n",
            b"{\"version\":1,\"action\":\"status\",\"payload\":[]}\n",
            b"{\"version\":1,\"action\":\"status\",\"payload\":{},\"extra\":true}\n",
            br#"{"version":1,"action":"status","payload":{}}"#,
        ];
        for frame in invalid_frames {
            assert_eq!(
                reply(&hub, frame),
                json!({ "ok": false, "code": "invalid_request", "message": "请求格式有误。" })
            );
        }
    }

    #[test]
    fn parses_tool_action_and_enforces_frame_limit() {
        let mut line =
            br#"{"version":1,"action":"notify","payload":{"title":"Title","body":"Body"}}"#
                .to_vec();
        line.resize(MAX_FRAME as usize - 1, b' ');
        line.push(b'\n');
        let frame = parse(&line).unwrap();
        assert_eq!(frame.action, "notify");
        assert_eq!(frame.payload["body"], "Body");
        line.pop();
        line.push(b' ');
        line.push(b'\n');
        assert_eq!(parse(&line).unwrap_err().code, "invalid_request");
    }

    #[test]
    fn submit_requires_confirmation_and_login() {
        let dir = TestDir::new();
        let hub = logged_out_hub(&dir);
        let submit = |confirmed| {
            let frame = json!({ "version": 1, "action": "submit_demand", "payload": { "confirmed": confirmed } });
            reply(&hub, format!("{frame}\n").as_bytes())
        };
        assert_eq!(submit(json!("true"))["code"], "confirmation_required");
        assert_eq!(submit(json!(true))["code"], "not_logged_in");
        let rooms = b"{\"version\":1,\"action\":\"list_rooms\",\"payload\":{}}\n";
        assert_eq!(reply(&hub, rooms)["code"], "not_logged_in");

        let status = b"{\"version\":1,\"action\":\"status\",\"payload\":{}}\n";
        let response = reply(&hub, status);
        assert_eq!(response["ok"], true);
        assert_eq!(response["action"], "status");
        assert_eq!(response["data"]["loggedIn"], false);
    }

    #[test]
    fn update_requires_explicit_confirmation_and_demand_id() {
        let dir = TestDir::new();
        let hub = logged_out_hub(&dir);
        let update = |payload| {
            let frame = json!({ "version": 1, "action": "update_demand", "payload": payload });
            reply(&hub, format!("{frame}\n").as_bytes())
        };
        for payload in [
            json!({"demandId": "d1"}),
            json!({"demandId": "d1", "confirmed": false}),
            json!({"demandId": "d1", "confirmed": "true"}),
        ] {
            assert_eq!(update(payload)["code"], "confirmation_required");
        }
        assert_eq!(
            update(json!({"confirmed": true}))["code"],
            "invalid_request"
        );
        assert_eq!(
            update(json!({"demandId": "d1", "confirmed": true}))["code"],
            "not_logged_in"
        );
    }
}
