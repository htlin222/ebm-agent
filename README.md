# Evidence-Based Medicine (EBM) AI Agent

## 1. 專案願景與核心哲學 (Core Philosophy)

本專案旨在打造一個執行 **實證醫學（EBM）5A 流程** 的數位研究助理，而非單純的聊天機器人。架構設計嚴格遵循以下兩大原則：

*   **Platform-Agnostic（平台無關性）：** Agent 的業務邏輯、工作流與記憶與底層大語言模型（LLM）、執行環境及介面完全解耦。可隨時在 Claude、Gemini 或本地端開源模型（如 Llama/Qwen）之間無痛切換，並支援 CLI 獨立運行或透過 API 嵌入電子病歷（EMR）系統。
*   **Unix 哲學（純文字與管線化）：** 拒絕專有資料庫與黑盒封裝。所有的系統人設、評讀規則、工作流與記憶狀態皆以人類與機器皆可讀的 **純文字（Markdown / JSON）** 儲存，透過標準輸入輸出（Pipe）串接，並使用 Git 進行版本控制與審計。

---

## 2. 專案目錄結構 (Directory Structure)

```text
ebm-agent/
├── README.md               # 本專案架構說明與開發規格（Claude Code 進入點）
├── CLAUDE.md               # Claude Code 專屬工作指令與程式碼規範
├── SOUL.md                 # Agent 核心原則：嚴謹度、防幻覺紅線、引用規範
├── pyproject.toml          # uv 專案設定（tools 僅用標準函式庫；dev：pytest、ruff）
├── .env.example            # NCBI_API_KEY / NCBI_EMAIL / SCOPUS_API_KEY 範本
├── workflows/              # EBM 5A 標準作業程序（純文字 Skills，跨模型可攜）
│   ├── 1_ask.md            # PICO、問題類型路由、PubMed / CT.gov 檢索式 🛑 中斷點
│   ├── 2_acquire.md        # 檢索、初篩（map-reduce）、去重與 NCT 連結 🛑 中斷點
│   ├── 3_appraise.md       # 依設計載入檢核表、逐字佐證、GRADE
│   ├── 4_apply.md          # 個人化絕對效果；醫師版 clinician.md 與病人版 patient.md 兩份報告、各自過護欄
│   ├── 5_assess.md         # 流程自評、交付前複驗、知識庫寫入（TTL）
│   └── checklists/         # rob2 / quadas2 / quips / robins / amstar2
├── agent/                  # 唯一接觸 LLM 的地方（非確定性）
│   ├── llm_adapter.py      # prompt in → text out；Anthropic / OpenAI 相容（含 Ollama、vLLM）/ Gemini；PHI 外送護欄
│   └── runner.py           # 自動跑 ask、acquire 至中斷點；初篩 map-reduce，ID 由程式填、不經 LLM
├── tools/                  # 確定性 CLI（stdout JSON、stderr log、exit 0/1/2/3）
│   ├── pubmed_client.py    # E-utilities：search / fetch（abstract only，預留全文介面）
│   ├── ctgov_client.py     # ClinicalTrials.gov API v2：get / search（含結果與關聯 PMID）
│   ├── scopus_client.py    # Scopus Search API：僅檢索輔助，對回 PMID 後交 PubMed 取摘要
│   ├── stats_calc.py       # ARR/RRR/NNT(CI)/RR/OR、Sens/Spec/LR、事後機率、個人化 NNT
│   ├── phi_scrubber.py     # 規則式去識別化（台灣格式：身分證、民國日期…）
│   ├── session.py          # session_state.json 唯一寫入者：5A 順序、中斷點、來源登記
│   └── verify_output.py    # 防幻覺硬護欄 C1–C9（引用、數字、標註、免責、醫囑、PHI、NLM 來源標示、病人版白話）
├── memory/
│   ├── session_state.json  # 單次查詢狀態機（執行期產生，不進版控）
│   └── knowledge_base.md   # 跨次累積的臨床實證摘要（含 review_by TTL）
├── evals/                  # 模型切換回歸測試集（Golden Dataset）
│   ├── benchmark_cases.json
│   └── score_case.py       # 確定性評分（不呼叫 LLM）
└── tests/                  # pytest；PubMed / CT.gov 以錄製 fixture 測試
```

---

## 3. 待拍板之架構規格 (MECE Architecture Specs)

在開始撰寫程式碼與 Prompt 之前，需先針對以下 5 個正交維度確認實作細節（Architecture Decision Records）：

### 3.1 資料來源與防幻覺 (Acquisition & Grounding)
*   **文獻顆粒度：** ✅ `[已決定 2026-12-07]` MVP 僅抓 PubMed Abstract（輸出標註 `abstract only`）；`pubmed_client.py` 預留全文介面，第二階段再接 PMC OA XML。
*   **資料源邊界：** ✅ `[已決定 2026-12-07]` PubMed + ClinicalTrials.gov（API v2，新增 `tools/ctgov_client.py`）。專科學會指引（NCCN / ESMO）暫不納入。
    *   ✅ `[已決定 2026-12-07]` 加入 Scopus，但**僅作檢索輔助**（`tools/scopus_client.py`）：不取摘要、不可直接成為引用來源，必須對回 PubMed PMID；不寫入長期知識庫。理由：Elsevier API Service Agreement §2.4 限制 Scopus 資料接入 AI 系統（含 RAG、快取）與長期保存。
*   **防幻覺硬護欄：** ✅ `[已實作 2026-12-07]` `tools/verify_output.py`（C1–C9）＋ `session.py`（候選清單與評讀佐證必須對回已抓取原文）。必須透過 Python 腳本強制比對，確保 Agent 輸出的每一個 `PMID` 與數據皆存在於 `tools/pubmed_client.py` 抓回的原始資料中，查無資料時觸發強制退場機制。

### 3.2 臨床推理與評讀引擎 (Clinical Reasoning & Appraisal)
*   **問題類型路由：** ✅ `[已實作 2026-12-07]` `1_ask` 判定 `question_type`，`3_appraise` 依研究設計載入 `checklists/`。需自動辨識臨床問題屬於「治療（Therapy）」、「診斷（Diagnosis）」、「預後（Prognosis）」或「病因（Etiology）」，並動態掛載對應的評讀標準。
*   **證據衝突處理：** 當多篇高品質研究結論衝突時，依「研究設計等級 > 樣本數與追蹤時間 > 異質性 ($I^2$) > 族群相似度」給予權重。
*   **確定性統計計算：** ✅ `[已實作 2026-12-07]` `tools/stats_calc.py`。所有 ARR、NNT 的換算必須交由 `tools/stats_calc.py` 執行，嚴禁讓 LLM 自行心算。

### 3.3 上下文與記憶管理 (Context & State Management)
*   **Token 預算控制：** 大量文獻需經過 Map-Reduce 摘要壓縮後再進入最終評讀，避免 Context Window 過載導致中間遺忘。
*   **記憶隔離與過期機制：** 單次問診狀態（`session_state.json`）與長期知識庫（`knowledge_base.md`）分離，並為臨床指引設定過期淘汰標籤（TTL）。

### 3.4 人機協作與安全護欄 (Human-in-the-Loop & Guardrails)
*   **強制中斷點（Breakpoints）：** ✅ `[已實作 2026-12-07]` 由 `session.py` 強制（未 approve → exit 3；上游修改 → 下游自動 stale）。
    1.  `1_ask` 生成 PICO 與檢索式後，**暫停**等待醫師確認關鍵字。
    2.  `2_acquire` 列出初步篩選文獻清單後，**暫停**等待醫師確認納入/排除。
*   **臨床責任邊界：** 所有輸出強制加上決策輔助免責標記，不產出直接醫囑。

### 3.5 部署、隱私與維運 (Infra, Privacy & Ops)
*   **個資去識別化（PHI De-identification）：** 任何包含病歷片段的輸入，在送出外部 LLM API 前，必須先經過本地端 `tools/phi_scrubber.py` 剝離姓名、病歷號與精確日期。
*   **模型無關測試基準（Eval）：** 建立 `evals/benchmark_cases.json`，每次切換底層模型（如 Claude 切換至 Gemini 或地端 Llama）時執行回歸測試。
*   **主要觸發介面：** ✅ `[已決定 2026-12-07]` CLI 優先；核心寫成函式庫，日後 Local REST API（EMR 側邊欄）僅為薄包裝。

---

## 4. 快速上手 (Quick Start)

```bash
uv sync                                  # 安裝 dev 依賴（tools 本身只用標準函式庫）
uv run pytest                            # 單元測試（不打網路）
uv run pytest -m network                 # 真實 API 煙霧測試
```

一次完整流程（每步細節見 `workflows/`）：

```bash
uv run tools/session.py init < question.txt                     # 去識別化 + 建 session
uv run tools/session.py set-step ask < ask.json                 # PICO / 檢索式
uv run tools/session.py approve ask --by "Dr. X"                # 🛑 醫師確認
uv run tools/pubmed_client.py search --term '...' | uv run tools/pubmed_client.py fetch \
  | uv run tools/session.py add-sources                         # 原文入庫
uv run tools/session.py set-step acquire < acquire.json         # 候選清單
uv run tools/session.py approve acquire --by "Dr. X"            # 🛑 醫師確認
uv run tools/stats_calc.py therapy --control-events ... | uv run tools/session.py add-sources
uv run tools/session.py set-step appraise < appraise.json       # 佐證逐字比對原文
uv run tools/verify_output.py report.md                         # 護欄：失敗即 exit 3
```

以 LLM 自動跑到中斷點（在 `.env` 設定 `EBM_LLM_PROVIDER` 等，見 `.env.example`）：

```bash
uv run tools/session.py init < question.txt
uv run agent/runner.py ask                                      # 🛑 停在 ask 中斷點
uv run tools/session.py approve ask --by "Dr. X"
uv run agent/runner.py acquire --retmax 50 --max-screen 30      # 🛑 停在 acquire 中斷點
uv run tools/session.py approve acquire --by "Dr. X"
```

## 5. 尚未完成 (Roadmap)

- ✅ `[已實作 2026-12-07]` **LLM adapter 層**：`agent/llm_adapter.py`（純標準函式庫，不用廠商 SDK）。
  送往非本機端點前整段 prompt 再過 `phi_scrubber`，命中即 exit 3、不外送。
- 🟡 **自動 runner**：`agent/runner.py` 已涵蓋 `ask`、`acquire`（含 PubMed／CT.gov 檢索與 NCT 連結）；
  `appraise` / `apply` / `assess` 仍依 SOP 由人或外部 Agent 執行。Scopus 補漏尚未接入 runner。
- **全文**：`pubmed_client.fetch_fulltext` 已預留，第二階段接 PMC OA XML。
- 🟡 **Map-Reduce token 控制**：`acquire` 初篩已程式化（一次一篇 map、程式 reduce、`--max-screen` 上限）；
  `appraise` 的逐篇評讀與摘要壓縮尚未程式化。
- **evals runner**：`score_case.py` 可評分單一 session，尚無「跑完全部 case」的批次 harness。
- **Local REST API**：CLI 核心已是純函式，REST 為薄包裝，待 EMR 整合需求確定後實作。

## 6. 授權與引用

- **授權**：[MIT License](LICENSE)。本工具為研究輔助用途，輸出不構成醫療建議，臨床決策責任仍在醫師。
- **引用**：若在研究或發表中使用本專案，請依 [`CITATION.cff`](CITATION.cff) 引用
  （GitHub 頁面右側「Cite this repository」可直接產生 APA／BibTeX）。

```bibtex
@software{lin_ebm_agent_2026,
  author  = {Lin, Hsieh-Ting},
  title   = {EBM Agent: an auditable evidence-based medicine 5A research assistant},
  year    = {2026},
  version = {0.1.0},
  url     = {https://github.com/htlin222/ebm-agent}
}
```
