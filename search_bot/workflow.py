from typing import NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel
from typing_extensions import Literal


class State(TypedDict):
    thread: str
    round: int
    answers: NotRequired[dict]
    review: NotRequired[dict]
    reply: NotRequired[dict]
    result: NotRequired[str]
    approval: NotRequired[str]


class Reply(BaseModel):
    action: Literal["answer", "approve", "edit", "cancel", "refresh", "manual"]
    answers: dict[str, str | bool | int | float | list[str]] = {}


def snapshot_response(snapshot):
    pending = [item for task in snapshot.tasks for item in task.interrupts]
    return {
        "result": snapshot.values.get("result"),
        "pending": [{"id": item.id, **item.value} for item in pending],
        "recoverable": bool(snapshot.next and not pending),
    }


class ApplicationGraph:
    def __init__(self, store, browser, saver, round_limit):
        self.store = store
        self.browser = browser
        self.round_limit = round_limit
        graph = StateGraph(State)
        for node in (
            self.load_context_and_memory, self.inspect_and_fill_form, self.ask_missing_fields,
            self.approve_submission, self.handle_reply, self.submit_application,
        ):
            graph.add_node(node.__name__, node)
        graph.add_edge(START, "load_context_and_memory")
        graph.add_edge("load_context_and_memory", "inspect_and_fill_form")
        graph.add_conditional_edges("inspect_and_fill_form", self.inspect_route, {
            "end": END, "missing": "ask_missing_fields", "approval": "approve_submission",
        })
        graph.add_edge("ask_missing_fields", "handle_reply")
        graph.add_edge("approve_submission", "handle_reply")
        graph.add_conditional_edges("handle_reply", self.reply_route, {
            "end": END, "inspect": "load_context_and_memory", "submit": "submit_application",
        })
        graph.add_conditional_edges("submit_application", lambda state: "end" if state.get("result") else "inspect",
                                    {"end": END, "inspect": "load_context_and_memory"})
        self.graph = graph.compile(checkpointer=saver)

    def config(self, thread):
        return {"configurable": {"thread_id": thread}, "recursion_limit": self.round_limit * 8 + 16}

    def start(self, listing_id):
        thread, key = self.store.identity(listing_id)
        with self.store.db.lock(f"application:{thread}"):
            self.store.create(thread, key, listing_id)
            config = self.config(thread)
            if not self.graph.get_state(config).values:
                self.graph.invoke({"thread": thread, "round": 0}, config)
            return self.status(thread)

    def status(self, thread):
        self.store.context(thread)
        return {"thread_id": thread, **snapshot_response(self.graph.get_state(self.config(thread)))}

    def continue_run(self, thread, interrupt_id=None, reply=None):
        with self.store.db.lock(f"application:{thread}"):
            status = self.status(thread)
            config = self.config(thread)
            if reply is None:
                if not status["recoverable"]:
                    raise ValueError("The application has no interrupted execution to recover.")
                self.graph.invoke(None, config)
                return self.status(thread)
            matches = [item for item in status["pending"] if item["id"] == interrupt_id]
            if len(matches) != 1:
                raise ValueError("This review is no longer pending. Read the current application status.")
            prompt = matches[0]
            allowed = set(prompt["actions"])
            if reply.action not in allowed:
                raise ValueError("That action is unavailable for the current review.")
            if reply.action in {"answer", "edit"}:
                fields = prompt["missing"] if reply.action == "answer" else prompt["fields"]
                keys = {row["key"] for row in fields if row["type"] != "file"}
                if not reply.answers or set(reply.answers) - keys:
                    raise ValueError("Provide values using the editable keys in the current review.")
            elif reply.answers:
                raise ValueError("Answers are only valid with answer or edit.")
            self.graph.invoke(Command(resume={interrupt_id: reply.model_dump()}), config)
            return self.status(thread)

    def load_context_and_memory(self, state):
        return {"answers": self.store.load(state["thread"]), "approval": ""}

    def inspect(self, state):
        thread = state["thread"]
        context = self.store.context(thread)
        return self.browser.inspect(thread, context.listing.apply_url, state["answers"],
                                    lambda: self.store.upload(context.resume))

    def inspect_and_fill_form(self, state):
        thread = state["thread"]
        if state["round"] >= self.round_limit:
            return {"result": self.store.finish(thread, "failed", "round-limit", "review_limit")}
        review, _ = self.inspect(state)
        self.store.inspection(thread, state["round"], review)
        return {"review": review}

    @staticmethod
    def inspect_route(state):
        if state.get("result"):
            return "end"
        if any(field["type"] != "file" for field in state["review"]["missing"]):
            return "missing"
        return "approval"

    @staticmethod
    def reply_route(state):
        if state.get("result"):
            return "end"
        return "submit" if state.get("approval") else "inspect"

    @staticmethod
    def ask_missing_fields(state):
        reply = interrupt({"kind": "missing_fields", **state["review"],
                           "actions": ["answer", "refresh", "cancel"]})
        return {"reply": reply}

    @staticmethod
    def approve_submission(state):
        review = state["review"]
        actions = ["cancel", "refresh"]
        if review["fields"]:
            actions.append("edit")
        if review["manual_required"]:
            actions.append("manual")
        if not (review["manual_required"] or review["unsupported"] or review["missing"]):
            actions.append("approve")
        return {"reply": interrupt({"kind": "submission_review", **review, "actions": actions})}

    def handle_reply(self, state):
        thread = state["thread"]
        reply = Reply.model_validate(state["reply"])
        review = state["review"]
        if reply.action == "cancel":
            self.browser.drop(thread)
            return {"result": self.store.finish(thread, "cancelled", "cancelled")}
        if reply.action in {"edit", "answer"}:
            fields = review["missing"] if reply.action == "answer" else review["fields"]
            self.store.save(thread, state["round"], reply.answers, fields)
        if reply.action == "manual":
            self.browser.verify_manual(thread, self.store.context(thread).listing.apply_url)
        if reply.action == "approve":
            if not review["fingerprint"] or review["manual_required"] or review["missing"] or review["unsupported"]:
                raise ValueError("The reviewed application cannot be submitted.")
            return {"approval": review["fingerprint"]}
        return {"round": state["round"] + 1, "approval": ""}

    def submit_application(self, state):
        thread = state["thread"]
        context = self.store.context(thread)
        if context.listing.status == "submitted":
            return {"result": "submitted"}
        if context.submission_claimed:
            return {"result": self.store.finish(thread, "failed", "submit-uncertain", "submission_uncertain")}
        review, button = self.inspect(state)
        if (button is None or review["missing"] or review["manual_required"]
                or review["fingerprint"] != state.get("approval")):
            return {"approval": "", "round": state["round"] + 1}
        claim = self.store.claim(thread, review["fingerprint"])
        if claim == "submitted":
            return {"result": "submitted"}
        if claim == "unknown":
            return {"result": self.store.finish(thread, "failed", "submit-uncertain", "submission_uncertain")}
        try:
            confirmation = self.browser.click_and_confirm(button)
        except Exception:
            confirmation = None
        finally:
            self.browser.drop(thread)
        if confirmation:
            return {"result": self.store.finish(thread, "submitted", "submitted", confirmation=confirmation)}
        return {"result": self.store.finish(thread, "failed", "submit-uncertain", "submission_uncertain")}

