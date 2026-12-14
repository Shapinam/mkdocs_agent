# MkDocs Guide Agent

An AI agent that helps people use [MkDocs](https://github.com/mkdocs/mkdocs), the static site generator for project documentation. It answers questions from the official MkDocs user guide using retrieval-augmented generation (RAG), and it can check the current date and time. Everything runs locally with **LangGraph** and **Ollama**.

The agent has two tools:

- `search_mkdocs_docs(query)`: RAG over the MkDocs user guides (`docs/user-guide/*.md`)
- `get_time(timezone)`: the current date and time

On top of the usual tool-calling loop, I added a **supervisor** that routes every question. For any MkDocs question, the docs search always runs before the answering agent starts, so the agent can never answer from the model's memory alone.

---

## Contents

- [Project structure](#project-structure)
- [Setup](#setup)
- [How it works](#how-it-works)
- [Deliverable 1: Chunking method](#deliverable-1-chunking-method)
- [Deliverable 2: Chunk cleaning](#deliverable-2-chunk-cleaning)
- [Deliverable 3: Embedding model](#deliverable-3-embedding-model)
- [Deliverable 4: Vector database and distance metric](#deliverable-4-vector-database-and-distance-metric)
- [Deliverable 5: Sample questions and retrieved context](#deliverable-5-sample-questions-and-retrieved-context)
- [Deliverable 6: The agent](#deliverable-6-the-agent)
- [Deliverable 7: Agent traces](#deliverable-7-agent-traces)
- [Known limitations](#known-limitations)
- [Bonus 1: Multimodal search with CLIP](#bonus-1-multimodal-search-with-clip)
- [Bonus 2: Streamlit app](#bonus-2-streamlit-app)

---

## Project structure

```
mkdocs-agent/
├── mkdocs_agent.ipynb                  # all code: setup → chunking → cleaning → embeddings → Chroma → agent → traces → bonus 1 (CLIP)
├── agent.py                            # the final agent as a Python module (used by the app)
├── app.py                              # Streamlit chat app (bonus 2)
├── app_screenshot.png                  # the running app
├── agent_graph.png                     # the agent's graph (drawn by LangGraph)
├── traces.md                           # final agent traces (supervisor routing)
├── traces_v1_first_prompt.md           # earlier versions, kept to show how the agent was improved
├── traces_v2_stronger_prompt.md
├── traces_v3_decision_list.md
├── traces_v4_supervisor_reminder.md
├── traces_v5_supervisor_guardrail.md
├── requirements.txt
├── .gitignore                          # excludes .venv/, mkdocs/, chroma_db/
└── README.md
```

The MkDocs repository (the knowledge base) and the Chroma database are not committed: the notebook rebuilds both.

---

## Setup

**Requirements:** Python 3.10+ (tested on 3.12.10), Git, and [Ollama](https://ollama.com).

```bash
# 1. Models (run once)
ollama pull qwen3:4b-instruct     # chat model
ollama pull nomic-embed-text      # embedding model

# 2. Project
git clone <this-repo-url> mkdocs-agent
cd mkdocs-agent
git clone --depth 1 https://github.com/mkdocs/mkdocs.git    # the knowledge base

# 3. Environment
python -m venv .venv
.venv\Scripts\Activate.ps1        # Windows (PowerShell)
# source .venv/bin/activate       # macOS / Linux
pip install -r requirements.txt
```

Then open `mkdocs_agent.ipynb`, select the `.venv` kernel and run all cells. Section 9 (bonus 1) downloads the CLIP model from Hugging Face (about 600 MB) the first time. The first cell checks the setup: the Python path, the pulled models, a test answer, the embedding size (768), timezone support, and the 9 user-guide pages.

| Component | Choice |
|---|---|
| Chat model | `qwen3:4b-instruct` via Ollama (`temperature=0`, `num_ctx=8192`, no reasoning mode) |
| Embedding model | `nomic-embed-text` via Ollama |
| Vector database | Chroma (cosine distance) |
| Agent framework | LangGraph |

I used the instruct model rather than the thinking model (`qwen3:4b`) because every step of this agent is simple: route, call a tool, or answer from retrieved text. Thinking would add hundreds of hidden tokens per call, and it would use up context-window space needed for the retrieved chunks.

---

## How it works

```
Question → Supervisor (classifies it)
   ├─ REJECT    → polite rejection
   ├─ GREETING  → short direct reply
   ├─ TIME      → runs get_time, answers directly
   └─ DOCS/BOTH → runs search_mkdocs_docs (+ get_time) → Executor answers from the results
```

The RAG pipeline behind `search_mkdocs_docs`:

**Load → Chunk → Clean → Embed → Store (Chroma) → Retrieve top 3 → Generate**

---

## Deliverable 1: Chunking method

**Method: heading-based chunking with a size limit.** Each chunk is one topic, labelled with its full heading path.

### Why not the lab's method

I first measured the lab's method, which cuts before every `## ` heading, on the real MkDocs pages:

| | Lab method (`##` only) | My method |
|---|---|---|
| Chunks | 36 | 111 |
| Smallest | 20 characters (a heading with nothing under it) | 150 |
| Largest | 13,228 characters | 1,663 |
| Median | n/a | 791 |

Chunks of 10,000+ characters are a problem for two reasons. A single vector would blend many unrelated topics, and the embedding model cuts off input after about 2,000 tokens.

### Rules

1. **Skip `README.md` and `cli.md`.** `README.md` is only a list of links. `cli.md` contains only a `::: mkdocs-click` plugin directive, so it has no guide text.
2. **Split at every heading from `#` to `####`.** In these docs, each `###` is one topic. For example, every setting in `configuration.md` (`site_name`, `copyright`, …) has its own `###`.
3. **Ignore `#` lines inside code blocks.** The YAML examples contain comments like `# Query string example` that look like Markdown headings.
4. **Prefix every chunk with its heading path**, e.g. `[Configuration (mkdocs.yml settings) > Project information > copyright]`. Some chunk bodies are too short to carry their own context: the `copyright` section is one sentence and never says which file it belongs to (`mkdocs.yml`). The heading path adds that context.
5. **Split sections longer than 1,500 characters at blank lines, never inside a code block.** This keeps one idea per chunk. Three retrieved chunks (about 1,100 tokens) fit easily in the 8,192-token context window.
6. **Drop pieces under 80 characters.** These are page subtitles like "A detailed guide."

**Rejected alternative:** fixed-size chunks (every N characters). This cuts through sentences and YAML examples, and it ignores the structure the authors already gave the pages.

The one chunk above 1,500 characters (`Configuration > Documentation layout > validation`, 1,663) is a single YAML example longer than the limit. I kept it whole rather than break the example.

---

## Deliverable 2: Chunk cleaning

Before embedding, each chunk is stripped of markup noise, while its words and code are kept. I chose the rules by checking what these pages actually contain outside code blocks:

| Noise | Example | Action | Count |
|---|---|---|---|
| Link definitions | `[setup-GA4]: https://support.google.com/...` | Delete the line | 94 |
| Inline links | `[nav](configuration.md#nav)` | Keep the text: `nav` | 40 |
| Reference links | `[theme configuration options][theme]` | Keep the text | 23 |
| Raw HTML | `<div class="carousel">`, `<img src=...>` | Remove the tags | 17 lines |
| Images | `![Add Python to PATH](../img/win-py-install.png)` | Keep the alt text | 3 |
| Bold markers | `**default**: null` | Drop the `**` | 91 |
| HTML comments, `---` rules, `{ #id }` attributes | | Remove | a few |
| Note quote blocks | `> NOTE: ...` | Drop the `>`, keep the note | |

The assignment mentions `!!! note` admonitions, but these pages contain none. Notes are written as `> NOTE:` quote blocks instead.

**Deliberately kept:**

- **Code blocks:** many answers are config examples, so the YAML must stay exactly as written.
- **Inline code:** some real content looks like HTML. The docs say files are included as `` `<script>` `` tags, and the HTML rule must not delete that.
- **Link text:** the words carry the meaning; only the URLs are noise.

**Result:** 111 → 106 chunks. Five chunks were nothing but link definitions and became empty. About 9% of the text was removed as noise.

**Contextual header:** chunks from `configuration.md` get "(mkdocs.yml settings)" added to their heading path, because users ask about `mkdocs.yml` while the page calls itself "Configuration". The reason for this change is in [Deliverable 5](#the-header-fix).

---

## Deliverable 3: Embedding model

**Model: `nomic-embed-text`** (768 dimensions), run through Ollama, **with its task prefixes**.

| Reason | Detail |
|---|---|
| Built for retrieval | Trained to match questions to passages |
| Small and local | 274 MB; fits on my laptop's 4 GB GPU next to the 2.5 GB chat model |
| Input length | About 2,000 tokens in Ollama; my largest chunk is about 420 tokens |
| Consistency | Same model as the lab, so results are comparable |

**Alternatives considered:** `mxbai-embed-large` (often stronger on benchmarks, but about 670 MB and slower) and `all-minilm` (fast but weaker).

### Task prefixes

`nomic-embed-text` was trained with a label in front of every text: `search_document: ` for passages and `search_query: ` for questions. LangChain's `OllamaEmbeddings` doesn't add them, so I subclassed it:

```python
class NomicEmbeddings(OllamaEmbeddings):
    def embed_documents(self, texts):
        return super().embed_documents(["search_document: " + t for t in texts])
    def embed_query(self, text):
        return super().embed_query("search_query: " + text)
```

The labels only change the vectors. The stored chunk text, which the LLM reads, stays clean.

**Test, plain vs. prefixed** (top 3 chunks for each question):

| Question | Plain | With prefixes |
|---|---|---|
| How do I add a page to the navigation? | Configure Pages and Navigation ×3 | Configure Pages and Navigation ×3 |
| How do I set the copyright text in the footer? | `copyright`, `site_author`, Customizing Your Theme | `copyright`, `site_author`, Choosing your Theme > readthedocs |
| How do I deploy my docs to GitHub Pages? | GitHub Pages, Organization and User Pages, **Custom Domains** | GitHub Pages, Organization and User Pages, **Project Pages** |

Both versions put the correct chunk first every time. The prefixes improved the runner-up results in 1 of 3 questions and never made them worse, so I kept them, since this is also the documented way to use the model.

---

## Deliverable 4: Vector database and distance metric

**Database: Chroma. Metric: cosine distance.**

| Option | Decision |
|---|---|
| **Chroma** | Chosen. Runs in-process with no server, persists to disk (`chroma_db/`), and stores text and metadata next to the vectors. |
| FAISS | Very fast, but stores only vectors; text and metadata would need separate storage |
| pgvector | Needs a running PostgreSQL server, which is too much infrastructure for 106 chunks |

**Why cosine:** `nomic-embed-text` compares texts by the angle between their vectors. Chroma's default is L2, so I set cosine explicitly:

```python
Chroma.from_documents(clean_chunks, embeddings, collection_name="mkdocs_user_guide",
                      collection_metadata={"hnsw:space": "cosine"}, persist_directory="chroma_db")
```

The collection is deleted and rebuilt on every run, so re-running the notebook never stores chunks twice.

**Check:** Chroma returned the same top 3 chunks as my by-hand cosine test, with distances 0.303 / 0.344 / 0.354. These equal exactly 1 − the test's similarities (0.697 / 0.656 / 0.646).

---

## Deliverable 5: Sample questions and retrieved context

`retrieve(query, k=3)` returns the 3 closest chunks, each starting with `Source: <file>` and separated by `---`. The agent's search tool returns exactly this text. The full retrieved text for every question is in the notebook (section 6).

| Question | Top 3 chunks (cosine distance) |
|---|---|
| How do I add a page to the navigation? | 0.255 Configure Pages and Navigation · 0.259 Configure Pages and Navigation · 0.290 Configure Pages and Navigation |
| How do I set the copyright line in mkdocs.yml? | **0.186 Project information > copyright** · 0.235 Build directories > theme · 0.235 Localizing Your Theme > Usage |
| How do I deploy my docs to GitHub Pages? | 0.122 GitHub Pages · 0.177 Organization and User Pages · 0.190 Project Pages |
| How do I switch to the readthedocs theme? | 0.200 Choosing your Theme · 0.218 readthedocs · 0.229 readthedocs |
| How do I add my own CSS file to the site? | 0.252 Customizing Your Theme > Using the docs_dir · 0.262 Customizing Your Theme · 0.277 Build directories > extra_css |
| How do I make the build fail when there are warnings? | 0.276 Live Reloading > strict · 0.332 Documentation layout > validation · 0.375 readthedocs |
| How do I connect MkDocs to a MySQL database? *(not in the docs, on purpose)* | 0.278 Deploying your docs > Other Providers · 0.286 Internal links · 0.287 site_url |

The first result is correct for all 6 questions the docs can answer.

### The header fix

On the first run, the `copyright` question returned the wrong chunks. The `copyright` chunk is a single sentence, and it never mentions `mkdocs.yml`, the word the question used, so chunks full of YAML examples outranked it. Adding "(mkdocs.yml settings)" to the headers of configuration chunks fixed this:

| | Rank of the `copyright` chunk (of 106) | Distance |
|---|---|---|
| Before | 12 | 0.294 |
| After | **1** | **0.186** |

### Questions outside the docs

The MySQL distances (0.278–0.287) overlap with correct answers (navigation: 0.255–0.290). So a distance threshold cannot detect "not in the docs", and the LLM has to judge from the retrieved text. This shaped the agent's instructions.

---

## Deliverable 6: The agent

![Agent graph](agent_graph.png)

### Tools

| Tool | What it does | Notes |
|---|---|---|
| `search_mkdocs_docs(query)` | Returns the top 3 chunks from Chroma | Docstring tells the model to always search before answering MkDocs questions |
| `get_time(timezone)` | Returns the current date and time | Accepts IANA names (`Africa/Cairo`) or `local`. An invalid name returns a helpful message instead of crashing. |

### Architecture: supervisor routing

| Node | Type | Job |
|---|---|---|
| `supervisor` | LLM call + plain Python | Classifies the message as `DOCS`, `TIME`, `BOTH`, `GREETING` or `REJECT` (an unclear reply defaults to `DOCS`), then handles it:<br>• **REJECT:** returns a fixed polite rejection<br>• **GREETING:** writes a short reply about what it can help with<br>• **TIME:** runs `get_time` in code and answers directly<br>• **DOCS / BOTH:** writes the `search_mkdocs_docs` call (plus `get_time` for BOTH) and sends it to `tools` |
| `tools` | `ToolNode` | Runs the requested tool calls; tool errors are sent back to the LLM instead of crashing |
| `executor` | LLM with tools | Answers from the search results that are already in the conversation. It may search again with a shorter query if the first results look unrelated. |

**Why this design:** a small model sometimes skips the search when it thinks it already knows the answer. Here, the executor never decides *whether* to search: for every MkDocs question, the search has already run before the executor starts. A tool call is just data (`{"name", "args", "id"}`), so the supervisor's code writes it in the same format the LLM would, and the `ToolNode` runs it.

Short-term memory comes from LangGraph's `InMemorySaver` checkpointer, keyed by `thread_id`.

---

## Deliverable 7: Agent traces

Each question runs in its own thread. Full traces, with tool results and complete answers, are in [`traces.md`](traces.md).

| Type | Question | Supervisor decision | Tool calls (arguments) | Final answer |
|---|---|---|---|---|
| Docs only | How do I add a page to the navigation? | DOCS | `search_mkdocs_docs(query='How do I add a page to the navigation?')` | Explains the `nav` section of `mkdocs.yml`, with an example |
| Time only | What's today's date? | TIME | `get_time(timezone='local')` | "It is Monday 14 December 2026, …" |
| Both tools | Give me the copyright line for my mkdocs.yml with the current year. | BOTH | `search_mkdocs_docs(query='Give me the copyright line…')`, `get_time(timezone='local')` | Explains the `copyright` key, using the current year |
| No tool | Hi, what can you help me with? | GREETING | none | Lists what it can help with |
| Not in docs | How do I connect MkDocs to a MySQL database? | DOCS | `search_mkdocs_docs(query='How do I connect MkDocs to a MySQL database?')` | MkDocs is a static site generator and doesn't connect to databases |
| Off-topic | What's the capital of France? | REJECT | none | "Sorry, I can only help with questions about MkDocs … and with the current date and time." |

For DOCS and BOTH, the search query is the full question, because the supervisor's code makes the call.

### Execution log

Node by node, from `run_with_log()` in the notebook:

```
===== Both tools: Give me the copyright line for my mkdocs.yml with the current year.
Step 1: [supervisor]  plan = BOTH
                      calls tool search_mkdocs_docs({'query': 'Give me the copyright line for my mkdocs.yml with the current year.'})
                      calls tool get_time({'timezone': 'local'})
Step 2: [tools]       result from search_mkdocs_docs: 'Source: configuration.md [Configuration (mkdocs.yml settings) > Project informat...'
                      result from get_time: 'Monday 14 December 2026, 03:59:31 (UTC+0200)'
Step 3: [executor]    answer: 'The copyright line in `mkdocs.yml` can be set under the `copyright` key ...'

===== Not in docs: How do I connect MkDocs to a MySQL database?
Step 1: [supervisor]  plan = DOCS
                      calls tool search_mkdocs_docs({'query': 'How do I connect MkDocs to a MySQL database?'})
Step 2: [tools]       result from search_mkdocs_docs: 'Source: deploying-your-docs.md [Deploying your docs > Other Providers] ...'
Step 3: [executor]    answer: 'MkDocs does not support connecting to a MySQL database. It is a static site generator ...'

===== Off-topic: What's the capital of France?
Step 1: [supervisor]  plan = REJECT
                      answer: 'Sorry, I can only help with questions about MkDocs ...'
```

### How the agent was improved

I tested six versions. Each version's traces are kept in the repo:

| Version | File | Change | Docs | Time | Both | None | Not in docs |
|---|---|---|---|---|---|---|---|
| v1 | `traces_v1_first_prompt.md` | First system prompt | ✅ | ✅ | ❌ clock only | ✅ | ❌ no search |
| v2 | `traces_v2_stronger_prompt.md` | Stronger "always search" rules | ✅ | ❌ refused | ✅ | ✅ | ❌ no search |
| v3 | `traces_v3_decision_list.md` | Numbered decision-list prompt | ✅ | ✅ | ✅ | ✅ | ❌ no search |
| v4 | `traces_v4_supervisor_reminder.md` | Supervisor + guardrail that *reminds* the executor | ✅ | ✅ | ✅ | ✅ | ❌ executor refused the reminder |
| v5 | `traces_v5_supervisor_guardrail.md` | Supervisor + guardrail that *runs* the skipped tool afterwards | ✅ | ✅ | ✅ | ✅ | ✅ |
| **v6** | **`traces.md`** | **Supervisor routes; the search runs *before* the executor; no guardrail needed** | ✅ | ✅ | ✅ | ✅ | ✅ |

v6 also adds a sixth test case, an off-topic question, which is rejected.

**Lessons:**

- Prompt changes alone moved the problem around. Fixing the both-tools case in v2 broke the time-only case.
- A reminder (v4) is still only a request to the same model, and it argued back: *"I do not need to call `search_mkdocs_docs` because MkDocs does not support..."*
- Enforcing the rule in code fixed it. v5 corrected the executor after it skipped the search; v6 removes the choice entirely by running the search before the executor starts, which made the separate guardrail unnecessary.

---

## Known limitations

- **The supervisor is the single point of decision.** If it misclassifies an MkDocs question as REJECT or GREETING, nothing catches it. To reduce the risk, an unclear reply defaults to DOCS, and the DOCS rule includes "even if MkDocs may not support it". It classified all six test questions correctly.
- **The search query is the full question** for the first search, because code makes the call. The executor can search again with a shorter query if needed.
- **"Not covered" answers can use the model's own knowledge.** For the MySQL question, the search ran, but the answer says "MkDocs does not support…" rather than strictly "the user guide doesn't cover it".
- **Invented facts on tool-free paths:** the greeting reply once stated a made-up date, because it has no clock. The greeting prompt now forbids stating any date or time.
- **Small model:** a larger model such as `qwen3:14b` would likely follow the answer rules more closely, but it doesn't fit on a 4 GB GPU.
- **Retrieval trade-off:** the "(mkdocs.yml settings)" header fixed the `copyright` question, but it pushed some third-place results to less relevant chunks (for example, the `strict` question's 3rd result).

---

## Bonus 1: Multimodal search with CLIP

The agent's search tool also finds **screenshots** from `mkdocs/docs/img/` and attaches the best match to its results, but only when one really fits the question. The code is in section 9 of the notebook.

### Model and storage

- **Model:** CLIP (`openai/clip-vit-base-patch32`), loaded with Hugging Face `transformers`. CLIP has an image encoder and a text encoder trained to place a picture and a sentence describing it close together in the **same** 512-dimensional space, so a text question can find an image.
- **Storage:** a second collection, `mkdocs_images`, in the same Chroma database (`chroma_db/`), using cosine distance. CLIP vectors (512) and nomic text vectors (768) come from different models and can't be compared, so the images need their own collection. The text search is unchanged.
- **Why not CLIP for the text chunks too:** CLIP's text encoder reads at most 77 tokens, while the chunks average about 200.
- **Note:** I first tried `sentence-transformers`, but Windows Smart App Control blocked a scikit-learn DLL it imports, so I load CLIP directly with `transformers`.

### Images and captions

The 10 PNG screenshots are indexed. `plugin-events.svg` is skipped, because CLIP needs raster images. Each screenshot's caption is its alt text from the docs pages that use it, for example `![Add Python to PATH](../img/win-py-install.png)`. Generic alt texts like "Screenshot" are skipped, and the file name is used instead.

| Image | Caption | Used on |
|---|---|---|
| `color_mode_toggle_menu.png` | color mode toggle menu | user-guide/choosing-your-theme.md |
| `initial-layout.png` | The initial MkDocs layout | getting-started.md |
| `mkdocs_theme_dark_mode.png` | MkDocs theme in dark mode | user-guide/choosing-your-theme.md |
| `mkdocs_theme_light_mode.png` | MkDocs theme in light mode | user-guide/choosing-your-theme.md |
| `multipage.png` | multipage | getting-started.md |
| `readthedocs.png` | ReadTheDocs | getting-started.md, user-guide/choosing-your-theme.md |
| `screenshot.png` | The MkDocs live server | getting-started.md, user-guide/writing-your-docs.md |
| `search.png` | search | getting-started.md |
| `site-name.png` | The site_name setting | getting-started.md |
| `win-py-install.png` | Add Python to PATH | user-guide/installation.md |

### Choosing what to store: image only, caption only, or fused

I tested 9 questions: 6 that have a matching screenshot, and 3 text-only questions (copyright, build warnings, MySQL) that should get **no** image. Queries are written caption-style (`a screenshot of: <question>`). This alone raised image-only accuracy from 3/6 to 4/6, because CLIP was trained on captions, not questions.

Results with the original captions (before the "MkDocs" fix below):

| Stored vector | Correct | Lowest correct score | Highest no-image score | Threshold possible? |
|---|---|---|---|---|
| Image only | 4/6 | 0.282 | 0.318 | No: the ranges overlap |
| Caption only (CLIP text) | 6/6 | 0.882 | 0.852 | Yes, gap 0.030 |
| **Image + caption, fused** | **6/6** | **0.744** | **0.710** | **Yes, gap 0.034** |

**Image only fails** because the screenshots look alike (white documentation pages with a sidebar: readthedocs was confused with the light theme), and CLIP can barely read text inside images.

**Fused** stores each screenshot as the normalized sum of its image vector and its caption vector, so a match must both *look* right and be *described* right. I chose it over caption-only because it still uses the picture itself, which is the point of a multimodal embedding, and it has the larger gap.

**Threshold: 0.725**, halfway between the highest no-image score and the lowest correct match (first 0.710 and 0.744; after the fix below, 0.703 and 0.747).

### A fix found in the app: the word "MkDocs" biased the match

In the Streamlit app, "What does the MkDocs search box look like?" got `initial-layout.png` instead of `search.png`. The reason: some captions contain "MkDocs" ("The initial MkDocs layout", "MkDocs theme in dark mode"), so any question with "MkDocs" in it was pulled toward those screenshots. Every screenshot shows MkDocs, so the word says nothing about *which* one fits.

**Fix:** the word "MkDocs" is removed from the image-search question **and** from the captions before embedding (`mkdocs.yml` is kept). Removing it from only one side made it worse: the dark-mode question lost its match, because its caption still had the word and the question didn't.

Final test (9 questions + the 2 app questions with "MkDocs"):

| Question | Result |
|---|---|
| 5 questions with a matching screenshot (dark mode, readthedocs, Python PATH, search box, site name) | ✅ right screenshot |
| What does the MkDocs search box look like? · Where is the menu to switch between light and dark mode in MkDocs? | ✅ right screenshot |
| 3 text-only questions (copyright, build warnings, MySQL) | ✅ no image |
| Where is the menu to switch between light and dark mode? | ❌ `mkdocs_theme_dark_mode.png` (0.744) instead of `color_mode_toggle_menu.png` (0.747 when "in MkDocs" is added) |

So 10/11. I stopped tuning here: a clearer caption for the toggle menu ("…with Light, Dark and Auto options") made it worse (2 misses), and changing captions until my own test questions pass would just be overfitting to them.

### Connection to the agent

`search_mkdocs_docs` returns the 3 text chunks as before. If a screenshot passes the threshold, it appends:

```
Related screenshot: docs/img/win-py-install.png (shows: Add Python to PATH; used on: user-guide/installation.md)
```

The chat model only reads text, so it gets the path and caption, not the picture. The executor is told to mention the screenshot. If its final answer still leaves it out, code appends the `Related screenshot:` line, the same principle as the supervisor: rules that must always hold are enforced in code.

**Test with the agent:**

| Question | Screenshot | Answer |
|---|---|---|
| What does the dark mode of the MkDocs theme look like? | `mkdocs_theme_dark_mode.png` | Describes the dark mode and the `color_mode` setting, mentions the screenshot · Source: choosing-your-theme.md |
| How do I add Python to PATH when installing MkDocs on Windows? | `win-py-install.png` | Installation steps · Source: installation.md · screenshot line added by code |
| How do I set the copyright line in mkdocs.yml? | none | `copyright:` example · Source: configuration.md |

**A fix found during this test:** the supervisor first rejected the Python-PATH question as off-topic. I made the DOCS category say "including installing or setting up MkDocs", and added a code rule: a message that mentions "mkdocs" is never rejected. Later, "What does the search box look like?" (no "MkDocs") was also rejected, so the DOCS rule now says that questions about site features such as themes, pages, navigation, search or deploying count as DOCS even without the word "MkDocs", and REJECT is only for clearly unrelated topics (geography, sports, cooking).

### Bonus 1 limitations

- **The threshold is based on 11 questions, and the gap is small (0.044).** New questions could land on the wrong side.
- **Similar screenshots can swap.** The dark-theme page and the dark-mode toggle menu score almost the same for light/dark questions (0.744 vs 0.747), so the wrong one can win.
- **Image search only runs for questions the supervisor sends to DOCS or BOTH.** The DOCS rule covers site features (themes, pages, navigation, search, deploying) even without the word "MkDocs", but an unusual question could still be rejected first.
- **The model never sees the image**, only its path and caption.

---

## Bonus 2: Streamlit app

A running chat application for the agent.

![The Streamlit app](app_screenshot.png)

### Files

| File | Contents |
|---|---|
| `agent.py` | The final agent as a normal Python module, with the same logic as the notebook: chunking, cleaning, nomic embeddings, Chroma, CLIP screenshot search, both tools, and the supervisor and executor graph. `build_agent()` loads everything and returns an agent with one method, `ask(question, thread_id)`, which returns the answer, the supervisor's decision, the tool calls and any screenshot. |
| `app.py` | Only the user interface. It calls `agent.ask()` and shows the result. |

An app can't import code from a notebook, so the finished code lives in `agent.py`. The notebook remains the step-by-step development record.

`build_agent()` reuses the collections in `chroma_db/` if they exist. On a fresh clone, it builds them itself: about 1 minute for the 106 text chunks and 10 screenshots.

### Run

```bash
pip install -r requirements.txt
python agent.py          # quick command-line test: 3 questions with plan, tools, screenshot and answer
streamlit run app.py     # opens http://localhost:8501
```

Ollama must be running with both models pulled (see [Setup](#setup)).

### Features

- **Chat with memory:** each browser session is its own conversation (`thread_id`), so follow-up questions work. "New conversation" in the sidebar starts a fresh one.
- **Screenshots:** when the CLIP search finds a matching screenshot, the app displays the image itself under the answer.
- **"How the agent answered" panel:** under every answer, it shows the supervisor's decision and every tool call with its arguments and who made it (supervisor or executor), a live version of the deliverable 7 traces.
- **Loads once:** `@st.cache_resource` loads the models and database a single time, not on every message. Streamlit re-runs `app.py` on every interaction.

