"""Streamlit chat app for the MkDocs guide agent (bonus 2).

Run from the project folder:
    streamlit run app.py
"""
import uuid

import streamlit as st

from agent import build_agent

st.set_page_config(page_title="MkDocs Guide Agent", page_icon="📘")
st.title("MkDocs Guide Agent")
st.caption("Answers from the official MkDocs user guide · tells the current date and time · "
           "shows matching screenshots · runs locally with Ollama")


@st.cache_resource(show_spinner="Loading the models and the vector database (first run takes a minute)...")
def get_agent():
    """Built once per app process, not on every interaction."""
    return build_agent()


agent = get_agent()

if "thread_id" not in st.session_state:          # one conversation per browser session
    st.session_state.thread_id = uuid.uuid4().hex
    st.session_state.history = []

with st.sidebar:
    st.header("About")
    st.markdown(
        "A **supervisor** classifies each message:\n"
        "- **DOCS / BOTH:** the MkDocs user guide is searched first (plus the clock for BOTH), "
        "then the executor answers from the results\n"
        "- **TIME:** answered with the clock\n"
        "- **GREETING:** answered directly\n"
        "- **REJECT:** off-topic questions are declined"
    )
    st.markdown(
        "**Try:**\n"
        "- How do I add a page to the navigation?\n"
        "- What's today's date?\n"
        "- Give me the copyright line for my mkdocs.yml with the current year.\n"
        "- What does the dark mode of the MkDocs theme look like?"
    )
    if st.button("New conversation"):
        st.session_state.thread_id = uuid.uuid4().hex
        st.session_state.history = []
        st.rerun()


def show_details(details):
    """The screenshot (if any) and how the agent reached its answer."""
    if details.get("screenshot") and details["screenshot"].exists():
        st.image(str(details["screenshot"]), caption=details["screenshot"].name)
    with st.expander("How the agent answered"):
        st.markdown(f"Supervisor decision: **{details['plan']}**")
        if details["tool_calls"]:
            for name, args, by in details["tool_calls"]:
                st.code(f"{name}({args})   # called by the {by}", language="python")
        else:
            st.markdown("No tools used.")


for msg in st.session_state.history:             # replay the conversation on every rerun
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])
        if msg["role"] == "assistant":
            show_details(msg["details"])

if question := st.chat_input("Ask a question about MkDocs..."):
    st.session_state.history.append({"role": "user", "content": question})
    with st.chat_message("user"):
        st.markdown(question)

    with st.chat_message("assistant"):
        with st.spinner("Thinking..."):
            result = agent.ask(question, thread_id=st.session_state.thread_id)
        st.markdown(result["answer"])
        show_details(result)
    st.session_state.history.append({"role": "assistant", "content": result["answer"], "details": result})
