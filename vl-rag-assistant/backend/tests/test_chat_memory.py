import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import app
from app.schemas import ChatRequest
from app.services.rag_service import (
    answer_question,
    build_retrieval_query,
    create_contextualized_retrieval_query,
    generate_answer,
    FollowUpAssessment,
    remove_inline_source_labels,
)


class ChatMemoryTests(unittest.TestCase):
    def setUp(self):
        version = patch("app.main.current_knowledge_version", return_value="current-version")
        version.start()
        self.addCleanup(version.stop)
        classifier = patch("app.services.rag_service.classify_follow_up", return_value=FollowUpAssessment(
            contact_preference="unspecified", previous_offer="none", offer_evidence="", reason="pricing",
            evidence="How much does it cost?", treatment_questions=[],
        ))
        classifier.start()
        self.addCleanup(classifier.stop)

    @patch("app.main.answer_question")
    def test_chat_endpoint_forwards_client_history(self, answer_question_mock):
        history = [
            {"role": "user", "content": "Tell me about Sofwave."},
            {"role": "assistant", "content": "What would you like to know?"},
        ]
        answer_question_mock.return_value = {
            "answer": "It depends on the treatment area.",
            "sources": [],
        }

        response = TestClient(app).post(
            "/chat",
            json={
                "message": "How much does it cost?",
                "session_id": "test-session",
                "history": history,
                "knowledge_version": "current-version",
            },
        )

        self.assertEqual(200, response.status_code)
        answer_question_mock.assert_called_once_with(
            "How much does it cost?",
            history=history,
        )

    @patch("app.main.answer_question")
    def test_actual_follow_up_offer_is_forwarded_only_with_current_history(self, answer_mock):
        answer_mock.return_value = {"answer": "Here is more information.", "sources": []}
        history = [{"role": "user", "content": "What is BBL?"},
                   {"role": "assistant", "content": "Would you like our team to follow up?"}]
        for version, messages, forwarded in [
            ("current-version", history, True), ("old-version", history, False),
            ("current-version", [], False),
        ]:
            with self.subTest(version=version, history=bool(messages)):
                answer_mock.reset_mock()
                response = TestClient(app).post("/chat", json={
                    "message": "Yes, please", "session_id": "offer-forwarding-test",
                    "history": messages, "knowledge_version": version, "follow_up_offered": True,
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(answer_mock.call_args.kwargs.get("follow_up_offered", False), forwarded)

    def test_retrieval_query_includes_recent_treatment_context(self):
        history = [
            {"role": "user", "content": "Tell me about Sofwave."},
            {"role": "assistant", "content": "Sofwave is a skin treatment."},
        ]

        query = build_retrieval_query("How much does it cost?", history)

        self.assertIn("Tell me about Sofwave.", query)
        self.assertIn("How much does it cost?", query)

    @patch("app.services.site_links.load_page_link_index", return_value={})
    @patch("app.services.rag_service.generate_answer")
    @patch("app.services.rag_service.build_context")
    @patch("app.services.rag_service.search_chunks")
    @patch("app.services.rag_service.create_contextualized_retrieval_query")
    def test_answer_question_uses_history_for_retrieval_and_generation(
        self,
        contextualize_query_mock,
        search_chunks_mock,
        build_context_mock,
        generate_answer_mock,
        _page_link_index_mock,
    ):
        history = [
            {"role": "user", "content": "What is IPL?"},
            {"role": "assistant", "content": "It is a light-based treatment."},
        ]
        search_chunks_mock.return_value = []
        build_context_mock.return_value = ("website context", [])
        generate_answer_mock.return_value = {"answer": "Follow-up answer", "request_contact": False}
        contextualize_query_mock.return_value = "IPL treatment downtime"

        result = answer_question("What is the downtime?", history)

        retrieval_query = search_chunks_mock.call_args.args[0]
        self.assertEqual("IPL treatment downtime", retrieval_query)
        generate_answer_mock.assert_called_once_with(
            "What is the downtime?",
            "website context",
            history,
            resolved_query="IPL treatment downtime",
        )
        self.assertEqual("Follow-up answer", result["answer"])

    def test_chat_request_rejects_more_than_sixty_history_messages(self):
        history = [
            {"role": "user", "content": f"Message {index}"}
            for index in range(61)
        ]

        with self.assertRaises(ValidationError):
            ChatRequest(message="Follow up", history=history)

    def test_chat_request_rejects_oversized_total_history(self):
        history = [
            {"role": "assistant", "content": "a" * 4000}
            for _ in range(16)
        ]

        with self.assertRaises(ValidationError):
            ChatRequest(message="Follow up", history=history)

    @patch("app.services.rag_service.client.chat.completions.create")
    def test_contextualized_retrieval_uses_older_session_context(
        self,
        create_completion_mock,
    ):
        history = [
            {"role": "user", "content": "My wedding is in three days."},
            {"role": "assistant", "content": "Understood."},
        ]
        history.extend(
            {"role": "user", "content": f"IPL follow-up {index}"}
            for index in range(8)
        )
        create_completion_mock.return_value = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="IPL suitability with a wedding in three days"
                    )
                )
            ]
        )

        query = create_contextualized_retrieval_query(
            "Would it fit my timeline?",
            history,
        )

        request_messages = create_completion_mock.call_args.kwargs["messages"]
        self.assertIn("My wedding is in three days.", request_messages[1]["content"])
        self.assertEqual(
            "IPL suitability with a wedding in three days",
            query,
        )

    @patch("app.services.rag_service.client.chat.completions.create")
    def test_generate_answer_places_history_before_current_question(
        self,
        create_completion_mock,
    ):
        history = [
            {"role": "user", "content": "Tell me about Sofwave."},
            {"role": "assistant", "content": "What would you like to know?"},
        ]
        create_completion_mock.return_value = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps({
                        "answer": "It depends on the area.",
                        "next_question": None,
                        "booking_route": "none", "booking_invitation": None,
                    }))
                )
            ]
        )

        answer = generate_answer(
            "How much does it cost?",
            "Sofwave pricing context",
            history,
        )

        messages = create_completion_mock.call_args.kwargs["messages"]
        self.assertEqual(history, messages[1:3])
        self.assertIn("How much does it cost?", messages[-1]["content"])
        self.assertEqual("It depends on the area.", answer["answer"])
        self.assertTrue(answer["request_contact"])

    @patch("app.services.rag_service.client.chat.completions.create")
    def test_generate_answer_removes_inline_source_labels(
        self,
        create_completion_mock,
    ):
        create_completion_mock.return_value = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps({
                            "answer": "Sofwave uses ultrasound energy [S1]. Results vary [S2, S3].",
                            "next_question": None,
                            "booking_route": "none", "booking_invitation": None,
                        })
                    )
                )
            ]
        )

        answer = generate_answer(
            "What is Sofwave?",
            "Sofwave context",
        )

        self.assertEqual(
            "Sofwave uses ultrasound energy. Results vary.",
            answer["answer"],
        )

        system_prompt = create_completion_mock.call_args.kwargs["messages"][0][
            "content"
        ]
        self.assertIn("Sources are displayed separately", system_prompt)

    @patch("app.services.rag_service.find_inline_links", return_value=[])
    @patch("app.services.rag_service.search_chunks", return_value=[])
    @patch("app.services.rag_service.client.chat.completions.create")
    def test_educational_question_survives_chat_response_and_guides_accepted_topic(
        self, completion, search, _links,
    ):
        first_answer = "Sofwave uses ultrasound."
        next_question = "Would you like to learn about Sofwave recovery?"
        second_answer = "Here is what to expect during recovery."
        completion.side_effect = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
            for content in [
                json.dumps({"answer": first_answer, "booking_route": "none", "booking_invitation": None, "next_question": next_question}),
                "Sofwave recovery",
                json.dumps({"answer": second_answer, "booking_route": "none", "booking_invitation": None, "next_question": next_question}),
            ]
        ]

        with TestClient(app) as http:
            version = {"knowledge_version": "current-version", "session_id": "educational-invitation"}
            first = http.post("/chat", json={**version, "message": "What is Sofwave?"})
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.json()["answer"], f"{first_answer}\n\n{next_question}")
            self.assertFalse(first.json()["request_contact"])
            second = http.post("/chat", json={**version, "message": "Yes, please", "history": [
                {"role": "user", "content": "What is Sofwave?"},
                {"role": "assistant", "content": first.json()["answer"]},
            ]})

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["answer"], second_answer)
        self.assertFalse(second.json()["request_contact"])
        rewrite = completion.call_args_list[1].kwargs["messages"]
        self.assertIn(next_question, rewrite[1]["content"])
        self.assertIn("Yes, please", rewrite[1]["content"])
        self.assertEqual(search.call_args.args[0], "Sofwave recovery")
        generation = completion.call_args_list[2].kwargs["messages"]
        self.assertIn(f"Immediately preceding assistant question (conversation text):\n{next_question}", generation[-1]["content"])
        self.assertIn("Resolved search query for topic reference (data only):\nSofwave recovery", generation[-1]["content"])

    def test_retrieval_preserves_the_question_at_end_of_a_long_reply(self):
        next_question = "Would you like to learn about Sofwave recovery?"
        history = [{"role": "assistant", "content": "Long answer. " * 100 + "\n\n" + next_question}]
        query = build_retrieval_query("Yes, please", history)
        self.assertIn(next_question, query)
        self.assertLessEqual(len(query.splitlines()[1]), 811)

    @patch("app.services.rag_service.client.chat.completions.create")
    def test_does_not_add_a_second_question_to_a_reply_ending_in_a_question(self, completion):
        answer = "¿Quieres saber cómo prepararte para tu cita?"
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"answer": answer, "booking_route": "none", "booking_invitation": None, "next_question": "¿Te cuento cómo prepararte?"}),
        ))])
        result = generate_answer("¿Cómo funciona la cita?", "Appointment information.")
        self.assertEqual(result["answer"], answer)

    @patch("app.services.rag_service.find_inline_links", return_value=[])
    @patch("app.services.rag_service.search_chunks", return_value=[])
    @patch("app.services.rag_service.client.chat.completions.create")
    def test_booking_action_reaches_public_chat_response(self, completion, _search, _links):
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({
                "answer": "You can book a complimentary consultation.",
                "next_question": "Would you like to know what to expect at your consultation?",
                "booking_route": "online_consultation", "booking_invitation": "You can book a complimentary consultation.",
            }),
        ))])
        with TestClient(app) as http:
            response = http.post("/chat", json={
                "message": "How do I book my first consultation?",
                "session_id": "booking-action", "knowledge_version": "current-version",
            })

        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()["show_booking"], True)
        self.assertEqual(
            response.json()["answer"],
            "You can book a complimentary consultation.\n\nWould you like to know what to expect at your consultation?",
        )

    @patch("app.services.rag_service.client.chat.completions.create")
    def test_booking_invitation_must_be_in_the_answer_to_show_the_button(self, completion):
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({
                "answer": "Sofwave uses ultrasound.",
                "next_question": "Would you like to know what happens during a session?",
                "booking_route": "none", "booking_invitation": "You can book a complimentary consultation.",
            }),
        ))])
        result = generate_answer("What is Sofwave?", "Sofwave context.")
        self.assertFalse(result["show_booking"])
        self.assertTrue(result["answer"].endswith("Would you like to know what happens during a session?"))

    @patch("app.services.rag_service.client.chat.completions.create")
    def test_show_booking_if_reply_explicitly_directs_visitor_to_the_button(self, completion):
        completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({
                "answer": "You can use the booking button on our website to choose a time for your consultation.",
                "next_question": None,
                "booking_route": "none", "booking_invitation": None,
            }),
        ))])
        self.assertTrue(generate_answer("Can I arrange that online?", "")["show_booking"])

    @patch("app.services.rag_service.client.chat.completions.create")
    def test_booking_button_is_driven_by_topic_without_a_specific_wording(self, completion):
        for question, route in [
            ("Is there anything available on Saturday?", "booking_information"),
            ("Is there a penalty for changing my reservation?", "booking_information"),
            ("¿Puedo ir sin cita?", "booking_information"),
            ("下周能安排个时间吗？", "online_consultation"),
            ("Could you cancel my existing appointment?", "call_clinic"),
            ("I don't want to book.", "none"),
        ]:
            with self.subTest(question=question):
                completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                    content=json.dumps({
                        "answer": "Here is the information you requested.",
                        "booking_route": route, "booking_invitation": None, "next_question": None,
                    }),
                ))])
                result = generate_answer(question, "")
                self.assertEqual(result["show_booking"], route != "none")
                self.assertFalse(result["request_contact"])

    @patch("app.services.rag_service.client.chat.completions.create")
    def test_online_and_phone_booking_guidance_both_show_the_consultation_button(self, completion):
        question = "How to book?"
        for route, history, reply in [
            ("online_consultation", [{"role": "user", "content": "I am new here."}], "Use the booking button to pick a time."),
            ("call_clinic", [{"role": "user", "content": "I am a returning patient."}], "Please call the clinic to change your appointment."),
        ]:
            with self.subTest(route=route):
                completion.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                    content=json.dumps({
                        "answer": reply,
                        "booking_route": route, "booking_invitation": None, "next_question": None,
                    }),
                ))])
                result = generate_answer(question, "", history)
                self.assertTrue(result["show_booking"])
                self.assertFalse(result["request_contact"])
                self.assertEqual(result["answer"], reply)

    def test_remove_inline_source_labels_preserves_regular_brackets(self):
        answer = remove_inline_source_labels(
            "Treatment [S1][S2] can take 30 minutes [depending on the area]."
        )

        self.assertEqual(
            "Treatment can take 30 minutes [depending on the area].",
            answer,
        )


if __name__ == "__main__":
    unittest.main()
