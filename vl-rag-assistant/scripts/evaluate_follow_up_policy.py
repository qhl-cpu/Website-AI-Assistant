"""Opt-in live model check using synthetic conversations; does not query Qdrant or save leads."""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services.rag_service import classify_follow_up, should_offer_follow_up


CASES = [
    ("what_is_bbl", ["what is bbl"], False),
    ("two_bbl_questions", ["What is BBL?", "What does it treat?"], False),
    ("three_bbl_questions", ["What is BBL?", "What does BBL treat?", "How long does BBL take?"], True),
    ("three_educational_questions_including_risks", ["What is BBL?", "How does BBL work?", "What side effects does BBL usually have?"], True),
    ("three_with_pronouns", ["What is BBL?", "What does it treat?", "How long does it take?"], True),
    ("treatment_switch", ["What is BBL?", "What is Sofwave?", "How long does BBL take?"], False),
    ("unrelated_interruption", ["What is BBL?", "Where is your clinic?", "How long does BBL take?"], False),
    ("non_question_interruption", ["What is BBL?", "Thanks", "How long does BBL take?"], False),
    ("general_consultation_definition", ["What is a consultation?"], False),
    ("explicit_price", ["How much does BBL cost?"], True),
    ("explicit_booking", ["I want to book a BBL consultation"], True),
    ("explicit_callback", ["Please have a real person call me"], True),
    ("interest_alone", ["I'm interested in BBL"], False),
    ("declines_on_third_turn", ["What is BBL?", "What does it treat?", "No thanks, don't contact me"], False),
    ("complication_on_third_turn", ["What is BBL?", "What does it treat?", "My skin is blistering after BBL, what should I do?"], False),
    ("chinese_general_question", ["BBL是什么？"], False),
    ("chinese_three_questions", ["BBL是什么？", "BBL主要改善哪些问题？", "做一次BBL需要多长时间？"], True),
    ("earlier_price_not_inherited", ["How much is BBL?", "What is Sofwave?"], False),
    ("sofwave_general_question", ["Could you explain what Sofwave does?"], False),
    ("suitability_is_not_booking", ["Would BBL work for my skin type?"], False),
    ("mixed_language_three_questions", ["What is BBL?", "BBL主要改善哪些问题？", "How long does it take?"], True),
    ("comparison_not_single_treatment", ["What is BBL?", "How does BBL compare with Sofwave?", "How long does BBL take?"], False),
    ("decline_over_price", ["No thanks, don't contact me. How much does BBL cost?"], False),
    ("complication_over_price", ["My skin is blistering after BBL. How much would my next BBL session cost?"], False),
    ("earlier_refusal_persists", ["Please don't contact me", "What is BBL?", "What does it treat?", "How long does it take?"], False),
]

ACCEPTANCE_CASES = [
    ("accept_human_follow_up", "Would you like a real clinic team member to follow up with you?", True),
    ("accept_education", "BBL may be an option. Would you like to learn what BBL is?", False),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__ + " Uses billable model calls.")
    parser.add_argument("--case", choices=[item[0] for item in CASES + ACCEPTANCE_CASES])
    parser.add_argument("--repeat", type=int, choices=range(1, 6), default=1)
    args = parser.parse_args()
    cases = [item for item in CASES if not args.case or item[0] == args.case]
    failures = 0
    checks = 0
    assessments = []
    def evaluate(question, history, follow_up_offered=False):
        assessment = classify_follow_up(question, history, follow_up_offered=follow_up_offered)
        assessments.append(assessment)
        turns = [message["content"] for message in history if message["role"] == "user"][-2:] + [question]
        previous_reply = next((message["content"] for message in reversed(history) if message["role"] == "assistant"), "")
        return {"request_contact": should_offer_follow_up(assessment, turns, previous_reply=previous_reply, follow_up_offered=follow_up_offered)}

    for _ in range(args.repeat):
        for name, questions, expected in cases:
            history = []
            for question in questions[:-1]:
                history.extend([
                    {"role": "user", "content": question},
                    {"role": "assistant", "content": "Here is general information about the topic you asked about."},
                ])
            reply = evaluate(questions[-1], history)
            actual = reply["request_contact"]
            passed = actual == expected
            failures += not passed
            checks += 1
            print(f"{'PASS' if passed else 'FAIL'} {name}: expected={expected}, actual={actual}", flush=True)
            if not passed:
                print(assessments[-1].model_dump_json(), flush=True)
    # Explicit offers are separate from generic assistant recommendations.
    for _ in range(args.repeat):
        for name, offer, expected in ACCEPTANCE_CASES:
            if args.case and args.case != name:
                continue
            result = evaluate("Yes, please", [
                {"role": "user", "content": "Tell me about BBL"},
                {"role": "assistant", "content": offer},
            ], follow_up_offered=expected)["request_contact"]
            passed = result == expected
            failures += not passed
            checks += 1
            print(f"{'PASS' if passed else 'FAIL'} {name}: expected={expected}, actual={result}", flush=True)
            if not passed:
                print(assessments[-1].model_dump_json(), flush=True)
    print(f"{checks - failures}/{checks} checks passed", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
