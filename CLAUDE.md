# CLAUDE.md — EBM Agent 開發指令

> 規格與架構決策以 `README.md` 為準；Agent 本身的行為準則以 `SOUL.md` 為準。
> 本檔只規範「Claude Code 在這個 repo 寫程式時」該怎麼做。

## 專案定位

實證醫學 5A（Ask → Acquire → Appraise → Apply → Assess）研究助理。
**不是聊天機器人**：每一步都產出可審計的純文字（Markdown / JSON），並以 pipe 串接。

## 架構硬規則

1. **平台無關**：業務邏輯（`workflows/`、`tools/`、`memory/`）不得 import 任何 LLM 廠商 SDK
   （`anthropic`、`openai`、`google.generativeai`…）。LLM 呼叫只能經由單一 adapter 層（`agent/llm_adapter.py`），
   其餘程式碼看到的只是「prompt in → text out」。
2. **確定性的事不給 LLM 做**：
   - 數值（ARR、RRR、NNT/NNH、OR/RR、95% CI、敏感度/特異度、LR、post-test probability）→ `tools/stats_calc.py`
   - 文獻存在性與 PMID → `tools/pubmed_client.py`（MVP 只抓 abstract，預留全文介面）
   - 試驗登錄與 NCT 編號 → `tools/ctgov_client.py`（ClinicalTrials.gov API v2）
   - Scopus → `tools/scopus_client.py`，**只當檢索輔助**：不取摘要（`field=` 白名單）、輸出不可直接
     `add-sources`、不可寫進 `memory/knowledge_base.md`（Elsevier 協議限制）
   - 去識別化 → `tools/phi_scrubber.py`
3. **防幻覺護欄必須是程式碼，不是 prompt**：輸出中的每一個 PMID 與數字，都要能以腳本比對回
   `memory/session_state.json` 裡抓回的原始資料；比對失敗 → 非零 exit code，流程中止。
4. **PHI 不出本機**：任何可能含病歷片段的輸入，先過 `phi_scrubber.py` 才能送往外部 API。
   測試資料一律使用合成病例，**嚴禁**把真實病歷放進 repo（含 `evals/`）。
5. **人機中斷點**：`1_ask` 產出 PICO／檢索式後、`2_acquire` 產出候選清單後，必須停下等醫師確認。
   不得為了「跑得順」而預設自動通過。

## tools/ 撰寫慣例

- Python ≥ 3.11，使用 `uv` + venv 管理（`uv add`、`uv run`），不用 pip 直裝。
- 每支 tool = **可單獨執行的 CLI**：stdin/args 輸入、stdout 輸出 JSON、stderr 輸出 log。
  - exit code：`0` 成功、`1` 使用錯誤、`2` 外部服務失敗、`3` 護欄攔截（查無資料／比對失敗）。
- 核心邏輯寫成純函式，CLI 只是薄包裝，方便 unit test 與日後包成 MCP / REST。
- 型別標註完整；lint/format 用 `ruff`。
- 外部 API（NCBI E-utilities）需遵守 rate limit（無 API key 3 req/s、有 key 10 req/s），
  API key 讀環境變數 `NCBI_API_KEY`，寫在 `.env`（不進版控），提供 `.env.example`。
- Scopus：9 req/s、每週 20,000 次；金鑰 `SCOPUS_API_KEY` 只放 header（`X-ELS-APIKey`），不放 URL。

## workflows/ 撰寫慣例

- 每份 workflow 是純 Markdown 的 SOP，任何模型讀了都能照做；結構固定：
  `目的 / 輸入 / 步驟 / 呼叫的 tool / 輸出格式（JSON schema）/ 中斷點 / 失敗處理`。
- 不寫特定模型的 prompt 技巧（例如 XML tag 偏好），保持跨模型可攜。

## 測試

- `pytest`；統計計算一律以教科書／已發表數值作為期望值（例：CER 0.20、EER 0.15 → ARR 0.05、NNT 20）。
- **禁止先跑程式再把輸出抄成期望值**；期望值由規格或文獻決定。
- 對 PubMed 的測試以錄製的 fixture 為主，真實網路呼叫標記 `@pytest.mark.network`，預設不跑。
- `evals/benchmark_cases.json` 是換模型時的回歸測試，不是 unit test。

## 其他

- 回覆與文件使用繁體中文；醫學術語、程式識別字保留英文。
- 刪檔用 `rip`，不用 `rm`；`cp`/`mv` 用 `command cp`/`command mv`。
- 不主動 commit；commit 前先確認。
