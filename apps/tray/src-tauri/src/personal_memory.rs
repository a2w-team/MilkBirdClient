use crate::api::{ApiResult, Failure};
use crate::session::{read_private_json, write_private_json};
use chrono::NaiveDate;
use serde_json::{Map, Value, json};
use std::collections::BTreeMap;
use std::path::Path;

const MEAL_LIMIT: usize = 30;

fn defaults() -> Value {
    json!({
        "homeBuilding": "",
        "diet": { "likes": [], "dislikes": [], "allergies": [], "budgetDefault": 40 },
        "meetingDefaults": { "durationMinutes": 60, "preferredBuildings": [] },
        "recentMeals": [],
        "notes": [],
    })
}

fn fields<'a>(value: &'a Value, allowed: &[&str]) -> ApiResult<&'a Map<String, Value>> {
    value
        .as_object()
        .filter(|object| object.keys().all(|key| allowed.contains(&key.as_str())))
        .ok_or_else(Failure::invalid_request)
}

fn text(value: &Value, max_bytes: usize, allow_empty: bool) -> ApiResult<&str> {
    value
        .as_str()
        .filter(|s| {
            s.len() <= max_bytes
                && !s.chars().any(char::is_control)
                && (allow_empty && s.is_empty() || !s.trim().is_empty())
        })
        .ok_or_else(Failure::invalid_request)
}

fn strings(value: &Value, max_items: usize, max_bytes: usize) -> ApiResult<()> {
    let items = value
        .as_array()
        .filter(|items| items.len() <= max_items)
        .ok_or_else(Failure::invalid_request)?;
    for item in items {
        text(item, max_bytes, false)?;
    }
    Ok(())
}

fn number(value: &Value, max: u64) -> ApiResult<()> {
    value
        .as_u64()
        .filter(|n| (1..=max).contains(n))
        .map(|_| ())
        .ok_or_else(Failure::invalid_request)
}

fn meal(value: &Value) -> ApiResult<Value> {
    fields(value, &["date", "meal", "place", "note"])?;
    let date = text(&value["date"], 10, false)?;
    if !NaiveDate::parse_from_str(date, "%Y-%m-%d").is_ok_and(|parsed| parsed.to_string() == date) {
        return Err(Failure::invalid_request());
    }
    let kind = text(&value["meal"], 64, false)?;
    let place = text(&value["place"], 96, false)?;
    let note = match value.get("note") {
        Some(note) => text(note, 128, true)?,
        None => "",
    };
    Ok(json!({ "date": date, "meal": kind, "place": place, "note": note }))
}

fn apply(memory: &mut Value, patch: &Value) -> ApiResult<()> {
    for (key, value) in fields(
        patch,
        &[
            "homeBuilding",
            "diet",
            "meetingDefaults",
            "notes",
            "appendMeal",
        ],
    )? {
        match key.as_str() {
            "diet" => {
                for (name, entry) in
                    fields(value, &["likes", "dislikes", "allergies", "budgetDefault"])?
                {
                    if name == "budgetDefault" {
                        number(entry, 1000)?;
                    } else {
                        strings(entry, 12, 48)?;
                    }
                    memory[key][name] = entry.clone();
                }
            }
            "meetingDefaults" => {
                for (name, entry) in fields(value, &["durationMinutes", "preferredBuildings"])? {
                    if name == "durationMinutes" {
                        number(entry, 1440)?;
                    } else {
                        strings(entry, 8, 32)?;
                    }
                    memory[key][name] = entry.clone();
                }
            }
            "appendMeal" => {
                let meal = meal(value)?;
                let meals = memory["recentMeals"].as_array_mut().ok_or_else(memory_io)?;
                meals.push(meal);
                meals.drain(..meals.len().saturating_sub(MEAL_LIMIT));
            }
            "homeBuilding" => {
                text(value, 32, true)?;
                memory[key] = value.clone();
            }
            "notes" => {
                strings(value, 10, 160)?;
                memory[key] = value.clone();
            }
            _ => unreachable!("known patch field"),
        }
    }
    Ok(())
}

fn memory_io() -> Failure {
    Failure::new("personal_memory_io", "无法读取或保存本机个人记忆。")
}

pub(crate) fn access(path: &Path, member_id: &str, patch: Option<&Value>) -> ApiResult {
    let mut members = read_private_json::<BTreeMap<String, Value>>(path)
        .map_err(|_| memory_io())?
        .unwrap_or_default();
    if let Some(patch) = patch {
        let memory = members.entry(member_id.into()).or_insert_with(defaults);
        apply(memory, patch)?;
        write_private_json(path, &members).map_err(|_| memory_io())?;
    }
    Ok(members.remove(member_id).unwrap_or_else(defaults))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::session::tests::TestDir;
    use std::fs;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn memory_is_private_persistent_and_scoped_by_member() {
        let dir = TestDir::new();
        let path = dir.path().join("personal-memory.json");
        assert_eq!(access(&path, "alice", None).unwrap(), defaults());
        assert!(!path.exists());

        access(
            &path,
            "alice",
            Some(&json!({
                "homeBuilding": "E1", "diet": {"likes": ["米饭"], "allergies": ["花生"]},
                "meetingDefaults": {"preferredBuildings": ["C6"]}, "notes": ["午饭清淡"]
            })),
        )
        .unwrap();
        let alice = access(
            &path,
            "alice",
            Some(
                &json!({"diet": {"budgetDefault": 30}, "meetingDefaults": {"durationMinutes": 45}}),
            ),
        )
        .unwrap();
        assert_eq!(
            alice["diet"],
            json!({
                "likes": ["米饭"], "dislikes": [], "allergies": ["花生"], "budgetDefault": 30
            })
        );
        assert_eq!(
            alice["meetingDefaults"],
            json!({"durationMinutes": 45, "preferredBuildings": ["C6"]})
        );
        assert_eq!(
            fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );

        assert_eq!(access(&path, "bob", None).unwrap(), defaults());
        access(&path, "bob", Some(&json!({"homeBuilding": "W3"}))).unwrap();
        assert_eq!(access(&path, "alice", None).unwrap(), alice);
        assert_eq!(access(&path, "bob", None).unwrap()["homeBuilding"], "W3");
    }

    #[test]
    fn keeps_last_thirty_meals_and_rejects_invalid_patch_atomically() {
        let dir = TestDir::new();
        let path = dir.path().join("personal-memory.json");
        for index in 0..32 {
            access(
                &path,
                "alice",
                Some(&json!({"appendMeal": {
                    "date": "2026-11-30", "meal": "午饭", "place": format!("Place {index}")
                }})),
            )
            .unwrap();
        }
        let saved = access(&path, "alice", None).unwrap();
        let recent = saved["recentMeals"].as_array().unwrap();
        assert_eq!(recent.len(), 30);
        assert_eq!(recent[0]["place"], "Place 2");
        assert_eq!(recent[29]["place"], "Place 31");
        assert_eq!(recent[29]["note"], "");

        for invalid in [
            json!({"notes": null}),
            json!({"diet": {"allergies": "花生"}}),
            json!({"diet": {"budgetDefault": 1001}}),
            json!({"meetingDefaults": {"durationMinutes": 0}}),
            json!({"notes": vec!["entry"; 11]}),
            json!({"homeBuilding": "校".repeat(11)}),
            json!({"appendMeal": {"date": "2026-02-30", "meal": "午饭", "place": "食堂"}}),
            json!({"appendMeal": {"date": "2026-11-30", "meal": "午饭"}}),
            json!({"homeBuilding": "E1", "recentMeals": []}),
        ] {
            assert_eq!(
                access(&path, "alice", Some(&invalid)).unwrap_err().code,
                "invalid_request"
            );
        }
        assert_eq!(access(&path, "alice", None).unwrap(), saved);
    }
}
