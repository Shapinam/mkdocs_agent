"""MkDocs guide agent, packaged as a module for the app.

Same logic as mkdocs_agent.ipynb:
  RAG over the MkDocs user guide (nomic-embed-text + Chroma) + a time tool,
  a supervisor that routes every question, and CLIP screenshot search (bonus 1).

Use it from Python:
    from agent import build_agent
    agent = build_agent()
    result = agent.ask("How do I add a page to the navigation?")
"""
import re
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import chromadb
import numpy as np
from PIL import Image
from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langchain_ollama import ChatOllama, OllamaEmbeddings
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

# ---------------------------------------------------------------- settings
CHAT_MODEL = "qwen3:4b-instruct"
EMBED_MODEL = "nomic-embed-text"
CLIP_NAME = "openai/clip-vit-base-patch32"

DOCS_ROOT = Path("mkdocs/docs")              # the cloned MkDocs repository
DOCS_DIR = DOCS_ROOT / "user-guide"          # text knowledge base
IMG_DIR = DOCS_ROOT / "img"                  # screenshots (bonus 1)
DB_DIR = "chroma_db"
TEXT_COLLECTION = "mkdocs_user_guide"
IMAGE_COLLECTION = "mkdocs_images"

SKIP_FILES = {"README.md", "cli.md"}         # no real guide text
MAX_CHARS = 1500                             # chunk size limit
MIN_CHARS = 80                               # drop near-empty pieces
IMAGE_THRESHOLD = 0.725                      # fused CLIP score needed: between 0.703 (no-image) and 0.747 (correct)
MKDOCS_WORD = re.compile(r"\bmkdocs\b(?!\.yml)", re.IGNORECASE)   # removed from image-search questions


# ================================================================ 1. Chunking (deliverable 1)
HEADING = re.compile(r"^(#{1,4}) (.+)")


def split_into_sections(text):
    """Cut a page at every heading (# to ####), ignoring '#' lines inside code blocks."""
    sections, path, body, in_code = [], [], [], False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
        match = None if in_code else HEADING.match(line)
        if match:
            if "\n".join(body).strip():
                sections.append((path, "\n".join(body).strip()))
            level = len(match.group(1))
            path = path[: level - 1] + [match.group(2).strip()]
            body = []
        else:
            body.append(line)
    if "\n".join(body).strip():
        sections.append((path, "\n".join(body).strip()))
    return sections


def split_long(body, max_chars=MAX_CHARS):
    """Split a long section at blank lines, never inside a code block."""
    paragraphs, current, in_code = [], [], False
    for line in body.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
        current.append(line)
        if not line.strip() and not in_code:
            paragraphs.append("\n".join(current))
            current = []
    if current:
        paragraphs.append("\n".join(current))

    pieces, piece = [], ""
    for para in paragraphs:
        if piece and len(piece) + len(para) > max_chars:
            pieces.append(piece.strip())
            piece = ""
        piece += para + "\n"
    if piece.strip():
        pieces.append(piece.strip())
    return pieces


# ================================================================ 2. Cleaning (deliverable 2)
AUTOLINK = re.compile(r"<(https?://[^>\s]+)>")
HTML_COMMENT = re.compile(r"<!--.*?-->")
HTML_TAG = re.compile(r"</?[a-zA-Z][^>]*>")
IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
INLINE_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
REF_LINK = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
SHORT_REF = re.compile(r"\[([^\]]+)\](?![(\[:])")
ATTR_LIST = re.compile(r"\{\s*:?\s*[#.][^}]*\}")
REF_DEF = re.compile(r"^\s*\[[^\]]+\]:\s*\S+")
HORIZ_RULE = re.compile(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$")
BLOCKQUOTE = re.compile(r"^\s*>\s?")


def clean_prose(line):
    """Clean one line of normal text, leaving `inline code` untouched."""
    parts = re.split(r"(`[^`]*`)", line)
    for i in range(0, len(parts), 2):
        p = parts[i]
        p = AUTOLINK.sub(r"\1", p)
        p = HTML_COMMENT.sub("", p)
        p = HTML_TAG.sub("", p)
        p = IMAGE.sub(r"\1", p)
        p = INLINE_LINK.sub(r"\1", p)
        p = REF_LINK.sub(r"\1", p)
        p = SHORT_REF.sub(r"\1", p)
        p = ATTR_LIST.sub("", p)
        parts[i] = p.replace("**", "")
    return "".join(parts)


def clean_text(text):
    """Clean a chunk body, leaving ``` code blocks untouched."""
    out, in_code = [], False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
            out.append(line)
            continue
        if in_code:
            out.append(line)
            continue
        if REF_DEF.match(line) or HORIZ_RULE.match(line):
            continue
        line = BLOCKQUOTE.sub("", line)
        out.append(clean_prose(line).rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def chunk_header(meta):
    """Heading path in front of each chunk; settings chunks also name the file they configure."""
    section = meta["section"]
    if meta["source"] == "configuration.md":
        section = section.replace("Configuration", "Configuration (mkdocs.yml settings)", 1)
    return f"[{section}]"


def load_chunks():
    """Load, chunk and clean the user guide -> list of Documents (106 chunks)."""
    chunks = []
    for page in sorted(DOCS_DIR.glob("*.md")):
        if page.name in SKIP_FILES:
            continue
        for heading_path, body in split_into_sections(page.read_text(encoding="utf-8")):
            section = " > ".join(heading_path)
            for piece in split_long(body):
                if len(piece) < MIN_CHARS:
                    continue
                piece = clean_text(piece)
                if len(piece) < MIN_CHARS:
                    continue
                meta = {"source": page.name, "section": section}
                chunks.append(Document(page_content=f"{chunk_header(meta)}\n{piece}", metadata=meta))
    return chunks


# ================================================================ 3. Embeddings (deliverable 3)
class NomicEmbeddings(OllamaEmbeddings):
    """nomic-embed-text with its task prefixes."""

    def embed_documents(self, texts):
        return super().embed_documents(["search_document: " + t for t in texts])

    def embed_query(self, text):
        return super().embed_query("search_query: " + text)


# ================================================================ Bonus 1: CLIP
class Clip:
    """CLIP image + text encoders, returning unit-length vectors in one shared space."""

    def __init__(self, name=CLIP_NAME):
        import torch
        from transformers import CLIPModel, CLIPProcessor
        self.torch = torch
        self.model = CLIPModel.from_pretrained(name).eval()
        self.proc = CLIPProcessor.from_pretrained(name)

    def _vectors(self, out):
        return out if isinstance(out, self.torch.Tensor) else out.pooler_output

    def images(self, images):
        inputs = self.proc(images=images, return_tensors="pt")
        with self.torch.no_grad():
            vecs = self._vectors(self.model.get_image_features(**inputs))
        return self.torch.nn.functional.normalize(vecs, dim=-1).numpy()

    def texts(self, texts):
        inputs = self.proc(text=texts, return_tensors="pt", padding=True, truncation=True)
        with self.torch.no_grad():
            vecs = self._vectors(self.model.get_text_features(**inputs))
        return self.torch.nn.functional.normalize(vecs, dim=-1).numpy()


IMG_REF = re.compile(r'!\[([^\]]*)\]\([^)]*?img/([\w.-]+)\)|<img [^>]*?src="[^"]*?img/([\w.-]+)"[^>]*?alt="([^"]*)"')


def load_image_captions():
    """Every PNG in docs/img with a caption (its alt text in the docs) and the pages that use it."""
    refs = {}
    for md in DOCS_ROOT.rglob("*.md"):
        for m in IMG_REF.finditer(md.read_text(encoding="utf-8")):
            alt, name = (m.group(1), m.group(2)) if m.group(2) else (m.group(4), m.group(3))
            refs.setdefault(name, []).append((alt, md.relative_to(DOCS_ROOT).as_posix()))
    images = []
    for path in sorted(IMG_DIR.glob("*.png")):
        found = refs.get(path.name, [])
        alts = [a for a, _ in found if a and a.lower() != "screenshot"]
        caption = max(alts, key=len) if alts else path.stem.replace("-", " ").replace("_", " ")
        images.append({"file": path.name, "caption": caption, "pages": sorted({p for _, p in found})})
    return images


# ================================================================ 4. Vector database (deliverable 4)
def build_text_collection(client, embeddings):
    if TEXT_COLLECTION in [c.name for c in client.list_collections()]:
        client.delete_collection(TEXT_COLLECTION)
    store = Chroma(client=client, collection_name=TEXT_COLLECTION, embedding_function=embeddings,
                   collection_metadata={"hnsw:space": "cosine"})
    store.add_documents(load_chunks())
    return store


def build_image_collection(client, clip):
    if IMAGE_COLLECTION in [c.name for c in client.list_collections()]:
        client.delete_collection(IMAGE_COLLECTION)
    images = load_image_captions()
    image_vecs = clip.images([Image.open(IMG_DIR / img["file"]).convert("RGB") for img in images])
    clean = [" ".join(MKDOCS_WORD.sub("", img["caption"]).split()) for img in images]   # no "MkDocs" on either side
    caption_vecs = clip.texts([f"a screenshot of {c}" for c in clean])
    fused = image_vecs + caption_vecs                                   # image + caption, fused
    fused /= np.linalg.norm(fused, axis=1, keepdims=True)
    store = client.create_collection(IMAGE_COLLECTION, metadata={"hnsw:space": "cosine"})
    store.add(
        ids=[img["file"] for img in images],
        embeddings=fused.tolist(),
        documents=[img["caption"] for img in images],
        metadatas=[{"path": f"docs/img/{img['file']}", "pages": ", ".join(img["pages"])} for img in images],
    )
    return store


def load_stores(embeddings, clip, rebuild=False):
    """Open chroma_db; build a collection only if it's missing (or rebuild=True)."""
    client = chromadb.PersistentClient(path=DB_DIR)
    names = [c.name for c in client.list_collections()]
    if rebuild or TEXT_COLLECTION not in names:
        text_store = build_text_collection(client, embeddings)
    else:
        text_store = Chroma(client=client, collection_name=TEXT_COLLECTION, embedding_function=embeddings)
    if rebuild or IMAGE_COLLECTION not in names:
        image_store = build_image_collection(client, clip)
    else:
        image_store = client.get_collection(IMAGE_COLLECTION)
    return text_store, image_store


# ================================================================ 5. Tools + agent (deliverable 6)
@tool
def get_time(timezone: str = "local") -> str:
    """Get the current date and time. Use it whenever the answer depends on today's date,
    the current year, or the current time.
    `timezone` is an IANA name like 'Africa/Cairo', 'Europe/London' or 'Asia/Tokyo', or 'local'."""
    try:
        now = datetime.now().astimezone() if timezone == "local" else datetime.now(ZoneInfo(timezone))
    except (ZoneInfoNotFoundError, ValueError):
        return f"Unknown timezone '{timezone}'. Use an IANA name like 'Europe/London'."
    return now.strftime("%A %d %B %Y, %H:%M:%S (UTC%z)")


SYSTEM = """You are an MkDocs guide assistant. The user's question is about MkDocs, and the MkDocs user guide has already been searched for it: the results are in the conversation above.

Rules:
- Answer only from the search results. If they don't answer the question, say the MkDocs user guide doesn't cover it.
- If the results look unrelated but the guide might still cover the topic, you may call search_mkdocs_docs again with a shorter query.
- If the current date or time is in the conversation, use it (for example for the current year).
- End your answer with "Source: <file>", using the file name from the results. Do not write any URLs.
- Keep answers short. Show mkdocs.yml examples when they help.
- If the results include a "Related screenshot" line, mention that screenshot's path in your answer."""

PLAN_PROMPT = """Classify the user's message. Reply with exactly one word:
DOCS - it asks about MkDocs, mkdocs.yml or documentation sites, including installing or setting up MkDocs (even if MkDocs may not support it). Questions about site features such as themes, pages, navigation, search or deploying count as DOCS, even if they don't say "MkDocs".
TIME - it asks only for the current date, year or time
BOTH - it needs the MkDocs docs AND the current date, year or time
GREETING - a greeting, thanks, or a question about what you can do
REJECT - clearly unrelated to MkDocs and documentation sites (for example geography, sports or cooking), and not about the date or time

Message: {question}"""

GREETING_PROMPT = """You are an MkDocs guide assistant. You answer questions about MkDocs from its official user guide, and you can look up the current date and time when someone asks for it.
Reply briefly and politely to this message, and say what you can help with.
Do not state any date, day or time in this reply: you don't know them unless you look them up.

Message: {question}"""

REJECTION = ("Sorry, I can only help with questions about MkDocs (from its official user guide) "
             "and with the current date and time.")


class AgentState(MessagesState):
    plan: str       # DOCS, TIME, BOTH, GREETING or REJECT


def _tool_call(name, args):
    """A tool request written by code (same format the LLM uses)."""
    return {"name": name, "args": args, "id": f"supervisor-{uuid.uuid4().hex[:8]}"}


def _screenshot_in(messages):
    """The 'Related screenshot' path found in these tool results, or None."""
    for m in messages:
        if m.type == "tool" and "Related screenshot: " in m.content:
            return m.content.split("Related screenshot: ")[1].split(" (")[0]
    return None


class MkDocsAgent:
    """The compiled LangGraph agent plus a simple ask() method for apps."""

    def __init__(self, graph):
        self.graph = graph

    def ask(self, question, thread_id="default"):
        """Ask one question. Returns the answer, the supervisor's decision, the tool calls and any screenshot."""
        config = {"configurable": {"thread_id": thread_id}}
        before = len(self.graph.get_state(config).values.get("messages", []))
        state = self.graph.invoke({"messages": [HumanMessage(question)]}, config)
        turn = state["messages"][before:]
        shot = _screenshot_in(turn)
        return {
            "answer": turn[-1].content,
            "plan": state["plan"],
            "tool_calls": [(c["name"], c["args"], m.name or "executor")
                           for m in turn if m.type == "ai" for c in m.tool_calls],
            "screenshot": DOCS_ROOT.parent / shot if shot else None,   # docs/img/x.png -> mkdocs/docs/img/x.png
        }


def build_agent(rebuild_index=False):
    """Load the models and the vector database, then build the agent graph."""
    llm = ChatOllama(model=CHAT_MODEL, temperature=0, reasoning=False, num_ctx=8192)
    embeddings = NomicEmbeddings(model=EMBED_MODEL)
    clip = Clip()
    text_store, image_store = load_stores(embeddings, clip, rebuild=rebuild_index)

    def retrieve(query, k=3):
        docs = text_store.similarity_search(query, k=k)
        return "\n\n---\n\n".join(f"Source: {d.metadata['source']}\n{d.page_content}" for d in docs)

    def best_image(query):
        query = MKDOCS_WORD.sub("", query)    # every screenshot shows MkDocs: the word only biases the match
        q_vec = clip.texts([f"a screenshot of: {query}"])[0]
        res = image_store.query(query_embeddings=[q_vec.tolist()], n_results=1)
        score = 1 - res["distances"][0][0]
        if score < IMAGE_THRESHOLD:
            return None
        return {"caption": res["documents"][0][0], **res["metadatas"][0][0]}

    @tool
    def search_mkdocs_docs(query: str) -> str:
        """Search the official MkDocs user guide. ALWAYS call this before answering any question
        about MkDocs, even if you think you already know the answer: installing it, writing pages,
        navigation, mkdocs.yml settings, themes, plugins, building or deploying a site.
        `query` is a short search phrase, e.g. 'add page to navigation' or 'copyright setting'."""
        result = retrieve(query)
        img = best_image(query)
        if img:
            result += (f"\n\n---\n\nRelated screenshot: {img['path']} "
                       f"(shows: {img['caption']}; used on: {img['pages']})")
        return result

    tools = [search_mkdocs_docs, get_time]
    llm_with_tools = llm.bind_tools(tools)

    def supervisor(state: AgentState):
        question = state["messages"][-1].content
        reply = llm.invoke(PLAN_PROMPT.format(question=question)).content.strip().upper()
        plan = next((p for p in ["BOTH", "DOCS", "TIME", "GREETING", "REJECT"] if p in reply), "DOCS")
        if plan == "REJECT" and "mkdocs" in question.lower():          # never reject an MkDocs question
            plan = "DOCS"

        if plan == "REJECT":
            return {"plan": plan, "messages": [AIMessage(REJECTION, name="supervisor")]}
        if plan == "GREETING":
            answer = llm.invoke(GREETING_PROMPT.format(question=question)).content
            return {"plan": plan, "messages": [AIMessage(answer, name="supervisor")]}
        if plan == "TIME":
            call = _tool_call("get_time", {"timezone": "local"})
            now = get_time.invoke(call["args"])
            return {"plan": plan, "messages": [
                AIMessage("", tool_calls=[call], name="supervisor"),
                ToolMessage(now, tool_call_id=call["id"], name="get_time"),
                AIMessage(f"It is {now}.", name="supervisor"),
            ]}
        calls = [_tool_call("search_mkdocs_docs", {"query": question})]   # DOCS / BOTH: search first
        if plan == "BOTH":
            calls.append(_tool_call("get_time", {"timezone": "local"}))
        return {"plan": plan, "messages": [AIMessage("", tool_calls=calls, name="supervisor")]}

    def after_supervisor(state: AgentState):
        return "tools" if state["plan"] in ("DOCS", "BOTH") else END

    def executor(state: AgentState):
        reply = llm_with_tools.invoke([SystemMessage(SYSTEM)] + state["messages"])
        if not reply.tool_calls:                                         # final answer
            last_q = max(i for i, m in enumerate(state["messages"]) if m.type == "human")
            shot = _screenshot_in(state["messages"][last_q:])
            if shot and shot not in reply.content:
                reply.content += f"\n\nRelated screenshot: {shot}"
        return {"messages": [reply]}

    builder = StateGraph(AgentState)
    builder.add_node("supervisor", supervisor)
    builder.add_node("tools", ToolNode(tools, handle_tool_errors=True))
    builder.add_node("executor", executor)
    builder.add_edge(START, "supervisor")
    builder.add_conditional_edges("supervisor", after_supervisor, ["tools", END])
    builder.add_edge("tools", "executor")
    builder.add_conditional_edges("executor", tools_condition)
    return MkDocsAgent(builder.compile(checkpointer=InMemorySaver()))


if __name__ == "__main__":       # quick command-line test: python agent.py
    agent = build_agent()
    for q in ["How do I add a page to the navigation?", "What's today's date?",
              "What does the dark mode of the MkDocs theme look like?"]:
        r = agent.ask(q, thread_id=q)
        print(f"\n### {q}\nplan: {r['plan']} | tools: {r['tool_calls']} | screenshot: {r['screenshot']}\n{r['answer']}")
