//! Export the existing rig at build time for the native voice demo.
use milkbird_pet::render::PetRenderer;
use milkbird_pet::state::{PetController, PetEvent, PetState};
use std::path::PathBuf;

fn main() {
    let dir = PathBuf::from(std::env::args_os().nth(1).expect("output directory"));
    std::fs::create_dir_all(&dir).unwrap();
    let mut renderer = PetRenderer::new(1.5);
    for (label, state) in [
        ("idle", PetState::Idle),
        ("talk", PetState::WalkHop),
        ("happy", PetState::Petted),
        ("listen", PetState::Perch),
    ] {
        let mut pet = PetController::new(42);
        pet.handle_event(PetEvent::DemoState(state));
        for frame in 0..24 {
            for _ in 0..5 {
                pet.tick(1.0 / 60.0);
            }
            renderer
                .render(&pet.compose_pose())
                .save_png(dir.join(format!("{label}-{frame}.png")))
                .expect("save frame");
        }
    }
}
