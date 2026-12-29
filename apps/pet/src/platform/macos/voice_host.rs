//! Optional in-process bridge. AppKit stays on the main thread. Swift only
//! receives user intents and sends ephemeral presentation updates.
use super::*;
use crate::state::{PetEvent, PetState};
use std::ffi::{CStr, c_char};
use std::rc::Weak;

type Callback = extern "C" fn(i32);
thread_local! {
    static EVENT: Cell<Option<Callback>> = const { Cell::new(None) };
    static RUNTIME: RefCell<Weak<RefCell<SharedRuntime>>> = const { RefCell::new(Weak::new()) };
    static LISTENING: Cell<bool> = const { Cell::new(false) };
}

pub(super) fn attach(runtime: &Rc<RefCell<SharedRuntime>>) {
    RUNTIME.with_borrow_mut(|r| *r = Rc::downgrade(runtime));
}

pub(super) fn enabled() -> bool {
    EVENT.get().is_some()
}

const TALK: isize = 301;
const TYPE: isize = 302;
const SAMPLE: isize = 303;
const PAUSE: isize = 304;
const CANCEL: isize = 305;
const CLICK: isize = 306;
const PRESS: isize = 307;

pub(super) fn press() {
    // A second press can become a hold or drag before the next mouseUp.
    command(PRESS);
}

pub(super) fn click(count: isize) -> bool {
    command(if count >= 2 { TYPE } else { CLICK })
}

pub(super) fn pause() {
    command(PAUSE);
}

pub(super) fn command(tag: isize) -> bool {
    if let Some(callback) = EVENT.get()
        && matches!(tag, TALK | TYPE | SAMPLE | PAUSE | CANCEL | CLICK | PRESS)
    {
        callback(tag as i32);
        return true;
    }
    false
}

pub(super) fn add_commands(mtm: MainThreadMarker, menu: &NSMenu, delegate: &PetAppDelegate) {
    let talk = if LISTENING.get() {
        "结束聆听"
    } else {
        "开始聆听"
    };
    add_menu_item(mtm, menu, talk, TALK, delegate, false);
    add_menu_item(mtm, menu, "打字给奶鸟…", TYPE, delegate, false);
    add_menu_item(mtm, menu, "取消当前任务", CANCEL, delegate, false);
    add_menu_item(mtm, menu, "体验语音预约", SAMPLE, delegate, false);
    menu.addItem(&NSMenuItem::separatorItem(mtm));
}

#[unsafe(no_mangle)]
pub extern "C" fn milkbird_run(callback: Callback) -> i32 {
    EVENT.set(Some(callback));
    let options = LaunchOptions {
        initial_mode: Some(BehaviorMode::StayPut),
        initial_state: Some(PetState::Idle),
        offline: true,
        ..Default::default()
    };
    i32::from(run(options).is_err())
}

/// The caption and keyboard panels follow this window, even when dragged.
#[unsafe(no_mangle)]
pub extern "C" fn milkbird_pet_window_number() -> isize {
    RUNTIME
        .with_borrow(Weak::upgrade)
        .and_then(|runtime| {
            let rt = runtime.try_borrow().ok()?;
            rt.pet_panel.as_ref().map(|panel| panel.windowNumber())
        })
        .unwrap_or(-1)
}

/// # Safety
/// Called synchronously from the main thread with a non-null UTF-8 C string.
/// The callback into Swift must defer any reentrant presentation until the next main turn.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn milkbird_show(text: *const c_char, listening: bool, success: bool) {
    let Some(mtm) = MainThreadMarker::new() else {
        return;
    };
    let Some(runtime) = RUNTIME.with_borrow(Weak::upgrade) else {
        return;
    };
    let text: String = unsafe { CStr::from_ptr(text) }
        .to_string_lossy()
        .chars()
        .take(20)
        .collect();
    {
        let mut rt = runtime.borrow_mut();
        let session = &mut rt.session;
        if listening || !text.is_empty() {
            session.controller.handle_event(PetEvent::WakeUp);
        }
        if success {
            session
                .controller
                .handle_event(PetEvent::DemoState(PetState::Petted));
        }
        if text.is_empty() || session.is_suspended() {
            session.bubble.dismiss();
        } else {
            session.bubble.show(text, 3.2, BubbleAction::Dismiss);
        }
        if LISTENING.replace(listening) != listening {
            session.controller.handle_event(PetEvent::TrayStatus {
                active_demands: u32::from(listening),
                unread_count: 0,
                urgent_pulse: false,
            });
            rt.refresh_status_menu(mtm);
        }
    }
    run_tick_and_schedule(&runtime, mtm);
}
