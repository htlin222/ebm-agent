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
├── CLAUDE.md               # Claude Code 專屬工作指令與程式碼規範（待建立）
├── SOUL.md                 # Agent 核心原則：嚴謹度、防幻覺紅線、引用規範
├── workflows/              # EBM 5A 標準作業程序（純文字 Skills）
│   ├── 1_ask.md            # 臨床問題拆解（PICO）與 PubMed 布林檢索式生成
│   ├── 2_acquire.md        # 文獻檢索策略、納入排除標準與資料去重
│   ├── 3_appraise.md       # 依問題類型動態載入評讀檢核表（ROB 2 / QUADAS-2 / PRISMA）
│   └── 4_apply.md          # 證據整合與醫病共享決策（SDM）衛教摘要生成
├── tools/                  # 外部工具與確定性計算腳本（MCP / Python）
│   ├── pubmed_client.py    # 串接 PubMed E-utilities API 抓取真實文獻與 PMID
│   ├── ctgov_client.py     # 串接 ClinicalTrials.gov API v2（NCT 編號與試驗結果）
│   ├── stats_calc.py       # 確定性統計計算腳本（ARR, NNT, CI 換算，避免 LLM 算術幻覺）
│   └── phi_scrubber.py     # 本地端病患個資（PHI）去識別化過濾器
├── memory/                 # 狀態與知識庫管理
│   ├── session_state.json  # 單次查詢暫存狀態機
│   └── knowledge_base.md   # 跨次累積的臨床實證摘要（含有效期限 TTL 標記）
└── evals/                  # 模型切換回歸測試集（Golden Dataset）
    └── benchmark_cases.json
```

---

## 3. 待拍板之架構規格 (MECE Architecture Specs)

在開始撰寫程式碼與 Prompt 之前，需先針對以下 5 個正交維度確認實作細節（Architecture Decision Records）：

### 3.1 資料來源與防幻覺 (Acquisition & Grounding)
*   **文獻顆粒度：** ✅ `[已決定 2026-12-07]` MVP 僅抓 PubMed Abstract（輸出標註 `abstract only`）；`pubmed_client.py` 預留全文介面，第二階段再接 PMC OA XML。
*   **資料源邊界：** ✅ `[已決定 2026-12-07]` PubMed + ClinicalTrials.gov（API v2，新增 `tools/ctgov_client.py`）。專科學會指引（NCCN / ESMO）暫不納入。
*   **防幻覺硬護欄：** 必須透過 Python 腳本強制比對，確保 Agent 輸出的每一個 `PMID` 與數據皆存在於 `tools/pubmed_client.py` 抓回的原始資料中，查無資料時觸發強制退場機制。

### 3.2 臨床推理與評讀引擎 (Clinical Reasoning & Appraisal)
*   **問題類型路由：** 需自動辨識臨床問題屬於「治療（Therapy）」、「診斷（Diagnosis）」、「預後（Prognosis）」或「病因（Etiology）」，並動態掛載對應的評讀標準。
*   **證據衝突處理：** 當多篇高品質研究結論衝突時，依「研究設計等級 > 樣本數與追蹤時間 > 異質性 ($I^2$) > 族群相似度」給予權重。
*   **確定性統計計算：** 所有 ARR、NNT 的換算必須交由 `tools/stats_calc.py` 執行，嚴禁讓 LLM 自行心算。

### 3.3 上下文與記憶管理 (Context & State Management)
*   **Token 預算控制：** 大量文獻需經過 Map-Reduce 摘要壓縮後再進入最終評讀，避免 Context Window 過載導致中間遺忘。
*   **記憶隔離與過期機制：** 單次問診狀態（`session_state.json`）與長期知識庫（`knowledge_base.md`）分離，並為臨床指引設定過期淘汰標籤（TTL）。

### 3.4 人機協作與安全護欄 (Human-in-the-Loop & Guardrails)
*   **強制中斷點（Breakpoints）：**
    1.  `1_ask` 生成 PICO 與檢索式後，**暫停**等待醫師確認關鍵字。
    2.  `2_acquire` 列出初步篩選文獻清單後，**暫停**等待醫師確認納入/排除。
*   **臨床責任邊界：** 所有輸出強制加上決策輔助免責標記，不產出直接醫囑。

### 3.5 部署、隱私與維運 (Infra, Privacy & Ops)
*   **個資去識別化（PHI De-identification）：** 任何包含病歷片段的輸入，在送出外部 LLM API 前，必須先經過本地端 `tools/phi_scrubber.py` 剝離姓名、病歷號與精確日期。
*   **模型無關測試基準（Eval）：** 建立 `evals/benchmark_cases.json`，每次切換底層模型（如 Claude 切換至 Gemini 或地端 Llama）時執行回歸測試。
*   **主要觸發介面：** ✅ `[已決定 2026-12-07]` CLI 優先；核心寫成函式庫，日後 Local REST API（EMR 側邊欄）僅為薄包裝。

---

## 4. 給 Claude Code 的啟動指令 (Next Steps)

當你在終端機啟動 `claude` 後，可直接複製以下指令來接續開發：

> 「請先閱讀專案根目錄的 `README.md`。我們現在要從零開始建置這個 Platform-Agnostic 的實證醫學 AI Agent。
> 1. 請先幫我建立上述的專案資料夾結構，並生成 `CLAUDE.md` 與 `SOUL.md` 的初版草稿。
> 2. 接著，請針對第 3 節『待拍板之架構規格』中標記為 `[待決定]` 的項目，向我逐一確認實作偏好，確認完畢後我們再開始寫 `workflows/` 與 `tools/`。」