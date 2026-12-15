"""The ordered compiler extraction recorded in inbox event 570."""

from .retrospective_split import execute_split_item
from .state import FactoryStore


PARENT = "debt-score-split-ir-stage-a-closure"
RETROSPECTIVE = "duty-bug-f9e47028d2e0"
REJECTED_HEAD = "4328c84ca"

_SLICES = (
    (
        "Separate symbolic work from closure drivers",
        "Separate the symbolic work from the drivers that assemble and close the compiler root.",
        "Move symbolic work behind an explicit interface and route closure drivers through it.",
        "The existing facade entry points produce the same outputs without running closure drivers inside the symbolic layer.",
    ),
    (
        "Remove the remaining reverse dependencies",
        "Break the remaining reverse dependencies between root assembly and accepted context inside the facade.",
        "Pass the required inputs explicitly across the boundary. Remove the reverse imports and calls.",
        "Root assembly and accepted context have no dependency cycle. Cover both paths through the facade.",
    ),
    (
        "Extract IR while preserving constructor authority",
        "Extract the compiler IR with its existing constructor authority intact.",
        "Move IR definitions and their authorized constructors together. Update callers to use the extracted interface.",
        "Authorized construction still succeeds and unauthorized construction still fails. Check equality for recursive types and values wrapping generated handles.",
    ),
    (
        "Extract Stage A",
        "Extract Stage A against the landed IR boundary.",
        "Move Stage A and its helpers behind an explicit Stage A interface with the existing inputs and outputs.",
        "Stage A produces the same IR and diagnostics through the facade and has no reverse dependency on closure.",
    ),
    (
        "Extract closure",
        "Extract closure against the landed Stage A and IR interfaces.",
        "Move closure and its drivers behind a closure interface. Keep assembly at the facade.",
        "Exercise the complete pipeline through the facade. Compare diagnostics, outputs and equality behavior with the established tests.",
    ),
)


def recover_event_570(store: FactoryStore) -> list[str]:
    parent = store.get_item(PARENT)
    if not parent:
        raise ValueError(f"Event 570 parent {PARENT!r} is missing")
    slices = []
    for index, (title, outcome, sketch, acceptance) in enumerate(_SLICES, 1):
        item = f"{PARENT}-s{index}"
        slices.append({
            "item": item,
            "title": title,
            "task_class": "standard",
            "depends_on": [],
            "spec_text": f"""item: {item}
allowed_languages: {", ".join(parent.allowed_languages)}
Outcome: {outcome}
Non-goals: Preserve existing behavior, public interfaces, and equality semantics for recursive types and values wrapping generated handles.
Keep Stage 2 on hold during the debt sprint.
Keep PostgreSQL landing on hold pending SQLite release-engine compatibility.
Keep the throughput proposal on hold pending owner approval.
Keep HTML and testgen behind the parent's reviewed completion decision.
Sketch: {sketch}
Use the landed master commit for the first slice and the preceding slice's landing for later slices.
Use {REJECTED_HEAD} as retrospective evidence. Start the implementation from the assigned landed base.
Acceptance: {acceptance}
Run the applicable existing tests and add focused regression coverage for the boundary changed here.
Require independent review of every changed hunk.
The parent closes only after its full sealed spec is verified at the final landed SHA.""",
        })
    return execute_split_item(
        store, PARENT, slices, retro_id=RETROSPECTIVE, expected_parent=parent,
        source_event=570, rejected_head=REJECTED_HEAD,
    )
