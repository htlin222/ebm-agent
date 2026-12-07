# 2_acquire — 文獻檢索、篩選與去重

## 目的

依醫師確認過的檢索式，抓回**真實存在**的文獻與試驗登錄，依納入排除標準初篩，
產出候選清單交醫師定案。本步驟的產物決定了後續**唯一可被引用**的來源範圍。

## 輸入

- `session_state.json` 中已 `approved` 的 `ask` 輸出（PICO、檢索式）。

## 步驟

1. **確認上一步已通過**：
   ```bash
   uv run tools/session.py require ask   # exit 3 → 停止，回到 1_ask 中斷點
   ```
2. **檢索 PubMed 並把原文登記為來源**（pipe 串接，不經手改）：
   ```bash
   uv run tools/pubmed_client.py search --term '<approved 主檢索式>' --retmax 50 \
     | uv run tools/pubmed_client.py fetch \
     | uv run tools/session.py add-sources
   ```
   - 依證據層級，先找 SR/MA；若有近 5 年高品質 SR，可優先以其為主，再補其後發表的 RCT。
3. **（選用）以 Scopus 補漏**：`ask` 有 `search_strategy.scopus` 且已設定 `SCOPUS_API_KEY` 時執行。
   Scopus 只提供書目，**可引用的依據仍是 PubMed 摘要**：
   ```bash
   uv run tools/scopus_client.py search --query '<approved Scopus 檢索式>' --count 50 --resolve-pmid \
     | uv run tools/pubmed_client.py fetch \
     | uv run tools/session.py add-sources
   ```
   - `--resolve-pmid` 會以 DOI 向 PubMed 反查缺少的 PMID；仍對不到者列在 `result.unresolved`。
   - `unresolved`（多為 Embase 系期刊、會議摘要）**不得成為候選卡**，因為沒有可比對的原文；
     改寫進輸出的 `scopus_unresolved`，由醫師決定是否另外取得全文。
   - Scopus 輸出不可直接 `add-sources`（工具會拒絕），也不可寫入 `memory/knowledge_base.md`
     （Elsevier API 協議限制長期保存與接入 AI 系統）。
   - 若 `scopus_client` exit 1（未設定金鑰）或 exit 2（401/403/429），略過本步並在 `searches` 註明，不影響流程。
4. **檢索 ClinicalTrials.gov**：
   ```bash
   uv run tools/ctgov_client.py search --cond '<cond>' --intr '<intr>' --page-size 50 \
     | uv run tools/session.py add-sources
   ```
   對文章摘要中出現的 NCT 編號（`registry_ids`），逐一 `ctgov_client.py get --nct ...` 抓完整紀錄並登記。
5. **初篩（map 階段，一次一篇）**：只讀 `session.py show` 中的標題與摘要，每篇產出一張候選卡
   （見輸出格式）。每張卡獨立判斷，不參考其他篇，以節省 context 並避免互相干擾。
   納入標準 = PICO 吻合 + 研究設計符合 `question_type`。排除時必須寫出**一個**主要排除理由：
   `wrong_population` / `wrong_intervention` / `wrong_comparator` / `wrong_outcome` /
   `wrong_design` / `duplicate` / `not_primary_research` / `other`（需說明）。
6. **去重與連結（reduce 階段）**：
   - 同一 PMID 只出現一次（PubMed 與 Scopus 命中同一篇時，`found_by` 列出兩者）。
   - 文章 `registry_ids` 與試驗 `nct_id` 相同者，視為同一研究：以文章為主卡，把 NCT 寫進 `linked`。
   - 同一試驗的次級分析、延伸追蹤：標 `secondary_publication_of`，不重複計入樣本。
   - 已登錄、狀態 `COMPLETED` 且 `has_results` 但查無對應文章 → 列入 `unpublished_with_results`（發表偏差線索）。
7. **寫入 session**（工具會檢查每個 pmid / nct_id 都已登記為來源，否則 exit 3）：
   ```bash
   uv run tools/session.py set-step acquire < acquire_output.json
   ```

## 呼叫的 tool

| tool | 用途 |
|---|---|
| `session.py require ask` | 中斷點檢查 |
| `pubmed_client.py search` / `fetch` | 取得 PMID 與摘要 |
| `scopus_client.py search` | （選用）Scopus 補漏，對回 PMID 後交給 `pubmed_client fetch` |
| `ctgov_client.py search` / `get` | 取得試驗登錄 |
| `session.py add-sources` | 原始資料入庫（引用的唯一來源） |
| `session.py set-step acquire` | 寫入候選清單 |

## 輸出格式（JSON schema）

```json
{
  "type": "object",
  "required": ["searches", "candidates"],
  "properties": {
    "searches": {"type": "array", "items": {"type": "object", "properties": {
      "source": {"enum": ["pubmed", "scopus", "ctgov"]}, "query": {"type": "string"},
      "count": {"type": "integer"}, "retrieved": {"type": "integer"},
      "run_at": {"type": "string"}}}},
    "candidates": {"type": "array", "items": {
      "type": "object",
      "properties": {
        "pmid": {"type": "string"},
        "nct_id": {"type": "string"},
        "found_by": {"type": "array", "items": {"enum": ["pubmed", "scopus", "ctgov"]}},
        "design": {"type": "string", "description": "依摘要判斷：SR/MA、RCT、cohort、case-control、cross-sectional…"},
        "pico_match": {"type": "object", "properties": {
          "P": {"type": "boolean"}, "I": {"type": "boolean"},
          "C": {"type": "boolean"}, "O": {"type": "boolean"}}},
        "decision": {"enum": ["include", "exclude", "uncertain"]},
        "exclusion_reason": {"type": "string"},
        "linked": {"type": "array", "items": {"type": "string"}},
        "secondary_publication_of": {"type": "string"}
      }
    }},
    "unpublished_with_results": {"type": "array", "items": {"type": "string"}},
    "scopus_unresolved": {"type": "array", "items": {"type": "object", "properties": {
      "eid": {"type": "string"}, "doi": {"type": "string"}, "title": {"type": "string"}}},
      "description": "Scopus 命中但對不到 PubMed 的紀錄；僅供醫師參考，不可引用"},
    "prisma_counts": {"type": "object", "properties": {
      "identified": {"type": "integer"}, "duplicates_removed": {"type": "integer"},
      "screened": {"type": "integer"}, "excluded": {"type": "integer"},
      "included": {"type": "integer"}}}
  }
}
```
每個 candidate 至少要有 `pmid` 或 `nct_id` 其中之一。

## 中斷點

🛑 **必須停下。** 向醫師呈現：
- 檢索紀錄與 PRISMA 式流量數字。
- 候選清單表格：`include` / `uncertain` 在上，`exclude` 在下並附理由。
- `unpublished_with_results`（若有）。
- `scopus_unresolved`（若有），並標示「資料來源：Scopus」。

醫師可以：
- 依清單確認：`uv run tools/session.py approve acquire --by "<醫師>"`
  （`decision` 為 `include` 者納入；`uncertain` 需醫師明確指定）
- 自訂最終清單：`uv run tools/session.py approve acquire --by "<醫師>" --include 26378978,NCT01131676`
- 退回重找：`uv run tools/session.py reject acquire --by "<醫師>" --reason "..."`

**只有醫師確認的納入清單可以在後續被引用**（`verify_output` C2 會強制檢查）。

## 失敗處理

| 狀況 | 處理 |
|---|---|
| `pubmed_client.py search` exit 3（0 筆） | 改用 `ask` 的放寬版檢索式重跑一次；仍 0 筆 → 在輸出中寫明，並直接進中斷點讓醫師決定。 |
| `pubmed_client.py fetch` exit 3（有 PMID 查無） | 移除查無的 PMID，於 `searches` 備註，繼續。 |
| 任何 client exit 2 | 稍後重試一次；仍失敗則停止並回報，不得以記憶中的文獻替代。 |
| `set-step acquire` exit 3 | 候選清單有未登記的來源 → 一定是手打或記憶來的 ID，刪除該項，不得補登。 |
| 候選數量 > 30 | 先只對 SR/MA 與大型 RCT 做卡片，其餘標 `uncertain` 並告知醫師。 |
