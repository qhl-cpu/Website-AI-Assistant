"""Checks backend enforcement; actual intent recognition has a separate live evaluation."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.services.rag_service import FollowUpAssessment, classify_follow_up, generate_answer, should_offer_follow_up


class FollowUpPolicyTests(unittest.TestCase):
    turns = ["What is BBL?", "What does it treat?", "How long does it take?"]

    def assessment(self, **overrides):
        return FollowUpAssessment.model_validate({
            "contact_preference": "unspecified", "previous_offer": "none", "offer_evidence": "", "reason": "three_treatment_questions", "evidence": self.turns[-1],
            "treatment_questions": [
                {"turn": index, "kind": "treatment_question", "treatment": "BBL", "evidence": text}
                for index, text in enumerate(self.turns, 1)
            ],
            **overrides,
        })

    def test_three_consecutive_questions_with_evidence_are_allowed(self):
        self.assertTrue(should_offer_follow_up(self.assessment(), self.turns))
        self.assertTrue(should_offer_follow_up(self.assessment(evidence=""), self.turns))

    def test_model_cannot_claim_three_questions_with_only_one_or_two_user_turns(self):
        for turns in [self.turns[:1], self.turns[:2]]:
            with self.subTest(turns=turns):
                assessment = self.assessment(evidence=turns[-1])
                self.assertFalse(should_offer_follow_up(assessment, turns))

    def test_missing_duplicate_and_different_treatment_entries_are_rejected(self):
        entries = self.assessment().model_dump()["treatment_questions"]
        for questions in [
            entries[:2], [entries[0], entries[0], entries[2]],
            [entries[0], {**entries[1], "treatment": "Sofwave"}, entries[2]],
            [{**entry, "treatment": " "} for entry in entries],
            [{**entry, "turn": 99} for entry in entries],
            [entries[0], {**entries[1], "kind": "other_question"}, entries[2]],
            [entries[0], {**entries[1], "kind": "not_a_question"}, entries[2]],
        ]:
            with self.subTest(questions=questions):
                self.assertFalse(should_offer_follow_up(self.assessment(treatment_questions=questions), self.turns))

    def test_evidence_must_come_from_each_actual_user_turn(self):
        entries = self.assessment().model_dump()["treatment_questions"]
        entries[1]["evidence"] = "An assistant recommendation or invented question"
        self.assertFalse(should_offer_follow_up(self.assessment(treatment_questions=entries), self.turns))
        self.assertFalse(should_offer_follow_up(self.assessment(reason="callback", evidence="Call me"), self.turns))
        self.assertFalse(should_offer_follow_up(self.assessment(reason="callback", evidence=" "), self.turns))

    def test_direct_requests_do_not_need_three_questions(self):
        for reason, text in [
            ("pricing", "How much is BBL?"), ("callback", "Please call me"),
            ("callback", "让顾问联系我"), ("pricing", "我想要具体报价"),
            ("treatment_plan", "我想下个月做，通常需要几次？"),
            ("treatment_plan", "I'm planning to have BBL next month; how many sessions would I need?"),
            ("accepted_follow_up", "Yes, please have your team contact me"),
        ]:
            with self.subTest(reason=reason):
                assessment = self.assessment(reason=reason, evidence=text, treatment_questions=[])
                if reason == "accepted_follow_up":
                    offer = "Would you like our clinic team to contact you?"
                    assessment.previous_offer = "human_contact"
                    assessment.offer_evidence = offer
                    self.assertTrue(should_offer_follow_up(assessment, [text], previous_reply=offer, follow_up_offered=True))
                else:
                    self.assertTrue(should_offer_follow_up(assessment, [text]))

    def test_booking_as_third_treatment_question_can_also_offer_contact(self):
        turns = ["does bbl hurt", "bbl down time", "Can I book a BBL consultation?"]
        assessment = self.assessment(
            reason="arrange_consultation", evidence=turns[-1],
            treatment_questions=[
                {"turn": index, "kind": "treatment_question", "treatment": "BBL", "evidence": turn}
                for index, turn in enumerate(turns, start=1)
            ],
        )
        self.assertTrue(should_offer_follow_up(assessment, turns))
        self.assertFalse(should_offer_follow_up(assessment, [turns[-1]]))
        self.assertFalse(should_offer_follow_up(assessment, turns, contact_status="dismissed"))

    @patch("app.services.rag_service.classify_follow_up")
    @patch("app.services.rag_service.client.chat.completions.create")
    def test_bbl_third_question_can_keep_all_three_features(self, completion, classifier):
        turns = ["does bbl hurt", "bbl down time", "bbl procedure"]
        history = [
            message for question in turns[:2] for message in (
                {"role": "user", "content": question},
                {"role": "assistant", "content": "Here is more information on that topic."},
            )
        ]
        classifier.return_value = self.assessment(
            evidence="", treatment_questions=[
                {"turn": index, "kind": "treatment_question", "treatment": "BBL", "evidence": turn}
                for index, turn in enumerate(turns, start=1)
            ],
        )
        booking = "You can book a complimentary consultation."
        question = "Would you like to know how to prepare for BBL?"
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({
                "answer": f"Your provider will walk you through the BBL procedure. {booking}",
                "next_question": question, "booking_route": "none", "booking_invitation": booking,
            }),
        ))])
        result = generate_answer(turns[-1], "", history)
        self.assertTrue(result["request_contact"])
        self.assertTrue(result["show_booking"])
        self.assertTrue(result["answer"].endswith(question))

    def test_chinese_acceptance_requires_an_actual_human_contact_offer(self):
        for kind, offer, expected in [
            ("human_contact", "需要顾问联系你吗？", True),
            ("information_only", "需要我继续介绍BBL吗？", False),
            ("none", "", False),
        ]:
            with self.subTest(kind=kind):
                assessment = self.assessment(
                    reason="accepted_follow_up", evidence="好的", contact_preference="requested",
                    previous_offer=kind, offer_evidence=offer, treatment_questions=[],
                )
                self.assertEqual(should_offer_follow_up(
                    assessment, ["好的"], previous_reply=offer, follow_up_offered=True,
                ), expected)

    def test_treatment_plan_requires_current_evidence_and_respects_suppression(self):
        text = "我想下个月做，通常需要几次？"
        assessment = self.assessment(reason="treatment_plan", evidence="我想下个月做", treatment_questions=[])
        self.assertFalse(should_offer_follow_up(assessment, [text, "BBL是什么？"]))
        self.assertFalse(should_offer_follow_up(assessment.model_copy(update={"evidence": ""}), [text]))
        self.assertFalse(should_offer_follow_up(assessment.model_copy(update={"contact_preference": "declined"}), [text]))
        for options in [{"internal": True}, {"contact_status": "dismissed"}, {"contact_status": "submitted"}]:
            with self.subTest(options=options):
                self.assertFalse(should_offer_follow_up(assessment, [text], **options))

    def test_accepting_information_cannot_be_treated_as_accepting_human_contact(self):
        for kind, evidence in [("information_only", "Would you like more information?"), ("none", "")]:
            assessment = self.assessment(reason="accepted_follow_up", evidence="Yes", previous_offer=kind, offer_evidence=evidence)
            self.assertFalse(should_offer_follow_up(assessment, ["Yes"], previous_reply=evidence))
        offer = "Would you like our clinic team to contact you?"
        assessment = self.assessment(reason="accepted_follow_up", evidence="Yes", previous_offer="human_contact", offer_evidence=offer)
        self.assertFalse(should_offer_follow_up(assessment, ["Yes"], previous_reply=offer, follow_up_offered=False))
        assessment = self.assessment(reason="accepted_follow_up", evidence="Yes", previous_offer="human_contact", offer_evidence="Invented offer")
        self.assertFalse(should_offer_follow_up(assessment, ["Yes"], previous_reply="Would you like more information?"))

    def test_exclusions_and_contact_status_override_the_question_threshold(self):
        for reason in ["none", "declined", "health_concern"]:
            self.assertFalse(should_offer_follow_up(self.assessment(reason=reason), self.turns))
        self.assertFalse(should_offer_follow_up(self.assessment(contact_preference="declined"), self.turns))
        for options in [{"internal": True}, {"contact_status": "dismissed"}, {"contact_status": "submitted"}]:
            self.assertFalse(should_offer_follow_up(self.assessment(), self.turns, **options))

    @patch("app.services.rag_service.client.with_options")
    def test_classifier_gets_user_turns_and_previous_reply_without_clinic_answer_instructions(self, options):
        history = [
            {"role": "user", "content": "An older BBL question?"},
            {"role": "assistant", "content": "Older assistant reply."},
            {"role": "user", "content": self.turns[0]},
            {"role": "assistant", "content": "BBL explanation."},
            {"role": "user", "content": self.turns[1]},
            {"role": "assistant", "content": "Most recent assistant reply."},
        ]
        completion = options.return_value.chat.completions.create
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=self.assessment().model_dump_json(),
        ))])
        assessment = classify_follow_up(self.turns[-1], history)
        self.assertEqual(assessment.reason, "three_treatment_questions")
        request = completion.call_args.kwargs
        payload = json.loads(request["messages"][-1]["content"])
        self.assertEqual(payload["recent_user_turns"], [
            {"turn": index, "content": text} for index, text in enumerate(self.turns, 1)
        ])
        self.assertEqual(payload["earlier_user_messages"], ["An older BBL question?"])
        self.assertEqual(payload["previous_assistant_reply"], "Most recent assistant reply.")
        self.assertEqual(request["temperature"], 0)
        self.assertNotIn("Clinic reference", str(request["messages"]))
        options.assert_called_once_with(timeout=10, max_retries=0)

    @patch("app.services.rag_service.client.with_options")
    def test_classifier_pairs_each_educational_acceptance_with_its_own_question(self, options):
        turns = ["what is sofwave", "yes", "好的"]
        session_question = "Would you like to know what happens during a Sofwave session?"
        results_question = "想了解 Sofwave 的预期效果吗？"
        history = [
            {"role": "user", "content": turns[0]},
            {"role": "assistant", "content": f"Sofwave uses ultrasound.\n\n{session_question}"},
            {"role": "user", "content": turns[1]},
            {"role": "assistant", "content": f"Here is what a session involves.\n\n{results_question}"},
        ]
        classified = self.assessment(previous_offer="information_only", evidence="", treatment_questions=[
            {"turn": index, "kind": "treatment_question", "treatment": "Sofwave", "evidence": text}
            for index, text in enumerate(turns, 1)
        ])
        completion = options.return_value.chat.completions.create
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=classified.model_dump_json(),
        ))])

        assessment = classify_follow_up(turns[-1], history)

        payload = json.loads(completion.call_args.kwargs["messages"][-1]["content"])
        self.assertEqual(payload["recent_user_turns"], [
            {"turn": 1, "content": turns[0]},
            {"turn": 2, "content": turns[1], "preceding_assistant_question": session_question},
            {"turn": 3, "content": turns[2], "preceding_assistant_question": results_question},
        ])
        self.assertTrue(should_offer_follow_up(assessment, turns))
        self.assertFalse(should_offer_follow_up(assessment, turns[:2]))

    @patch("app.services.rag_service.classify_follow_up")
    @patch("app.services.rag_service.client.chat.completions.create")
    def test_answer_receives_the_validated_decision_and_does_not_expose_assessment(self, completion, classifier):
        classifier.return_value = self.assessment()
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"answer": "Treatment duration varies.", "booking_route": "none", "booking_invitation": None, "next_question": None}),
        ))])
        result = generate_answer(self.turns[-1], "Website context")
        # A claimed third question cannot pass when no history was supplied.
        self.assertEqual(result, {"answer": "Treatment duration varies.", "show_booking": False, "request_contact": False})
        self.assertIn("Do not invite a contact follow-up", str(completion.call_args.kwargs["messages"]))
        history = [{"role": "user", "content": text} for text in self.turns[:-1]]
        result = generate_answer(self.turns[-1], "Website context", history)
        self.assertEqual(result, {"answer": "Treatment duration varies.", "show_booking": False, "request_contact": True})
        self.assertIn("visitor is eligible", str(completion.call_args.kwargs["messages"]))

    @patch("app.services.rag_service.classify_follow_up", side_effect=RuntimeError("offline"))
    @patch("app.services.rag_service.client.chat.completions.create")
    def test_classifier_failure_still_returns_an_answer_without_opening_a_form(self, completion, _classifier):
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"answer": "Here is general information.", "booking_route": "none", "booking_invitation": None, "next_question": None}),
        ))])
        result = generate_answer("What is BBL?", "Website context")
        self.assertEqual(result, {"answer": "Here is general information.", "show_booking": False, "request_contact": False})

    @patch("app.services.rag_service.client.with_options")
    @patch("app.services.rag_service.client.chat.completions.create")
    def test_new_intents_flow_from_structured_assessment_to_popup_decision(self, completion, options):
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"answer": "可以通过表单请求诊所团队跟进。", "booking_route": "none", "booking_invitation": None, "next_question": "想了解恢复期吗？"}),
        ))])
        for reason, text, offer in [
            ("callback", "让顾问联系我", ""),
            ("pricing", "我想要具体报价", ""),
            ("treatment_plan", "我想下个月做，通常需要几次？", "BBL的疗程次数因人而异。"),
            ("accepted_follow_up", "好的", "需要顾问联系你吗？"),
        ]:
            with self.subTest(reason=reason):
                accepted = reason == "accepted_follow_up"
                assessment = self.assessment(
                    reason=reason, evidence=text, treatment_questions=[],
                    previous_offer="human_contact" if accepted else "none",
                    offer_evidence=offer if accepted else "",
                )
                options.return_value.chat.completions.create.return_value = SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=assessment.model_dump_json()))],
                )
                history = [{"role": "user", "content": "BBL是什么？"}]
                if offer:
                    history.append({"role": "assistant", "content": offer})
                result = generate_answer(text, "Website context", history, follow_up_offered=accepted)
                self.assertTrue(result["request_contact"])
                self.assertEqual(result["answer"], "可以通过表单请求诊所团队跟进。\n\n想了解恢复期吗？")
                self.assertNotIn("reason", result)
                self.assertIn("visitor is eligible", str(completion.call_args.kwargs["messages"]))

    @patch("app.services.rag_service.classify_follow_up")
    @patch("app.services.rag_service.client.chat.completions.create")
    def test_explicit_booking_intent_takes_priority_over_contact_offer(self, completion, classifier):
        question = "Quiero reservar una consulta."
        classifier.return_value = self.assessment(reason="arrange_consultation", evidence=question)
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({
                "answer": "Puedes reservar una consulta gratuita.", "booking_route": "online_consultation",
                "booking_invitation": None, "next_question": None,
            }),
        ))])
        result = generate_answer(question, "", [{"role": "user", "content": "Me interesa Sofwave."}])
        self.assertTrue(result["show_booking"])
        self.assertFalse(result["request_contact"])
        self.assertNotIn("The visitor is eligible", str(completion.call_args.kwargs["messages"]))

    @patch("app.services.rag_service.classify_follow_up")
    @patch("app.services.rag_service.client.chat.completions.create")
    def test_confirmed_contact_intents_survive_an_online_booking_route(self, completion, classifier):
        for reason, text in [
            ("pricing", "How much does BBL cost?"),
            ("treatment_plan", "I plan to get BBL next month; how many sessions should I expect?"),
            ("callback", "Can I book, and can the team call me about pricing?"),
        ]:
            with self.subTest(reason=reason):
                classifier.return_value = self.assessment(reason=reason, evidence=text)
                completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                    content=json.dumps({
                        "answer": "Our team can also help with those details.",
                        "booking_route": "online_consultation", "booking_invitation": None, "next_question": None,
                    }),
                ))])
                result = generate_answer(text, "")
                self.assertTrue(result["request_contact"])
                self.assertTrue(result["show_booking"])


if __name__ == "__main__":
    unittest.main()
