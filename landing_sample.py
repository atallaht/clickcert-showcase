"""One standalone fictional question for the showcase landing page."""


def landing_sample():
    return {
        "id": "DEMO-001",
        "stem": ("Synthetic demo: A fictional training simulator asks you to "
                 "mark a practice attempt to revisit later. Which control does that "
                 "without changing your answer?"),
        "options": {"A": "Start over", "B": "Flag for review",
                    "C": "Submit the attempt", "D": "Clear the selection"},
        "correct": "B",
        "rationale": ("Flagging marks the item for review while preserving your "
                      "selection. This example demonstrates the interface, not exam content."),
        "source_reference": "Fictional interface example · no source material",
    }
