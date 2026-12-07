# 1_ask — 臨床問題拆解（PICO）與檢索式

## 目的

把醫師的臨床問題轉成：問題類型、結構化 PICO、可直接執行的 PubMed、Scopus 與 ClinicalTrials.gov 檢索式。
本步驟**不檢索、不回答問題**，只產出「要怎麼找」。

## 輸入

- 醫師的臨床問題（自由文字，可能含病歷片段）。
- `SOUL.md`（紅線與溝通規範）。

## 步驟

1. **去識別化並建立 session**（必做，PHI 不出本機）：
   ```bash
   uv run tools/session.py init < question.txt
   ```
   - exit 3 → 問題含疑似未標籤姓名。停止，請醫師改寫後重跑。
   - 之後一律使用 `session.py show` 中的 `question.text`（已去識別化），不再引用原始輸入。
2. **判定問題類型**，四選一。判斷不了就問醫師，不要猜：

   | question_type | 典型問句 | 最佳研究設計 |
   |---|---|---|
   | `therapy` | X 治療／預防是否有效、是否有害 | RCT → SR/MA of RCTs |
   | `diagnosis` | 檢查 X 能否診斷／排除 Y | 橫斷面研究（與參考標準獨立、盲性比較） |
   | `prognosis` | 有 Y 的病人未來發生 Z 的機率 | 起始世代研究（inception cohort） |
   | `etiology` | 暴露 X 是否造成 Y（含藥物傷害） | 世代研究、病例對照研究 |

3. **寫 PICO**（diagnosis 時 I = 待評估檢查、C = 參考標準；prognosis 時 I = 預後因子，C 可省略）。
   每個元素同時給：臨床用語、MeSH term（不確定的 MeSH 標「待確認」，不要捏造）、自由詞同義字。
4. **組 PubMed 檢索式**：
   - P、I 兩個概念為主；O 通常**不**放入檢索式（避免漏掉沒在摘要寫到該結果的研究）。
   - 每個概念：`"MeSH"[Mesh] OR 同義詞[tiab] OR ...`，概念之間 `AND`。
   - 依問題類型加 filter（擇一，並說明理由）：
     - therapy：`randomized controlled trial[pt] OR systematic review[pt] OR meta-analysis[pt]`
     - diagnosis：`sensitivity and specificity[Mesh] OR diagnostic accuracy[tiab]`
     - prognosis：`cohort studies[Mesh] OR prognosis[Mesh]`
     - etiology：`cohort studies[Mesh] OR case-control studies[Mesh]`
   - 給一個「主檢索式」，與一個「放寬版」（拿掉 filter 或某個同義詞群），供命中太少時使用。
5. **組 Scopus 檢索式**（選用；需已設定 `SCOPUS_API_KEY`）：把 PubMed 主檢索式的概念改寫成
   `TITLE-ABS-KEY(同義詞1 OR 同義詞2 ...) AND TITLE-ABS-KEY(...)`。Scopus 沒有 MeSH，靠自由詞；
   研究設計 filter 以自由詞表達（例：`TITLE-ABS-KEY(randomi*ed OR "meta-analysis")`），
   可加 `AND DOCTYPE(ar OR re)` 排除會議摘要。Scopus 僅作檢索輔助，用來補 PubMed 漏抓的文獻。
6. **組 ClinicalTrials.gov 檢索參數**：`cond`（P 的疾病）、`intr`（I）、必要時 `status`。
7. **先試跑估量**（只看筆數，不看內容，不算檢索）：
   ```bash
   uv run tools/pubmed_client.py search --term '<主檢索式>' --retmax 0
   ```
   把 `count` 與 `query_translation` 寫進輸出，讓醫師判斷寬嚴。
   - 0 筆 → 改用放寬版重試一次，兩者皆 0 則在輸出中如實說明。
   - > 500 筆 → 建議收窄（加 filter、限定年份），但仍交由醫師決定。
8. **寫入 session**，狀態自動變為 `pending_review`：
   ```bash
   uv run tools/session.py set-step ask < ask_output.json
   ```

## 呼叫的 tool

| tool | 用途 |
|---|---|
| `session.py init` | 去識別化 + 建立 session |
| `pubmed_client.py search` | 試跑檢索式取得命中數與 PubMed 的 query translation |
| `session.py set-step ask` | 寫入輸出 |

## 輸出格式（JSON schema）

```json
{
  "type": "object",
  "required": ["question_type", "pico", "search_strategy"],
  "properties": {
    "question_type": {"enum": ["therapy", "diagnosis", "prognosis", "etiology"]},
    "question_type_rationale": {"type": "string"},
    "pico": {
      "type": "object",
      "required": ["P", "I", "O"],
      "properties": {
        "P": {"$ref": "#/$defs/concept"},
        "I": {"$ref": "#/$defs/concept"},
        "C": {"$ref": "#/$defs/concept"},
        "O": {"type": "array", "items": {"$ref": "#/$defs/concept"},
              "description": "依病人重要性排序：死亡 > 重大事件 > 生活品質 > 替代指標"}
      }
    },
    "search_strategy": {
      "type": "object",
      "required": ["pubmed"],
      "properties": {
        "pubmed": {"type": "string"},
        "pubmed_broad": {"type": "string"},
        "pubmed_count": {"type": "integer"},
        "pubmed_query_translation": {"type": "string"},
        "scopus": {"type": "string", "description": "選用；Scopus TITLE-ABS-KEY 語法"},
        "ctgov": {"type": "object", "properties": {
          "cond": {"type": "string"}, "intr": {"type": "string"},
          "status": {"type": "array", "items": {"type": "string"}}}}
      }
    },
    "open_questions": {"type": "array", "items": {"type": "string"},
                       "description": "需要醫師補充或確認的地方"}
  },
  "$defs": {
    "concept": {
      "type": "object",
      "required": ["text"],
      "properties": {
        "text": {"type": "string"},
        "mesh": {"type": "array", "items": {"type": "string"}},
        "synonyms": {"type": "array", "items": {"type": "string"}}
      }
    }
  }
}
```

## 中斷點

🛑 **必須停下。** 向醫師呈現：問題類型與理由、PICO 表、主檢索式與命中數、`open_questions`。
醫師可以：
- 確認：`uv run tools/session.py approve ask --by "<醫師>"`
- 退回：`uv run tools/session.py reject ask --by "<醫師>" --reason "<原因>"`，依意見修改後重跑步驟 3–7。

在醫師確認前，不得執行 `2_acquire`（`session.py require ask` 會 exit 3）。

## 失敗處理

| 狀況 | 處理 |
|---|---|
| `session.py init` exit 3 | 疑似含姓名。停止，請醫師去識別化後重送，不要自行刪改。 |
| 問題類型無法判定、或同時涉及兩類 | 拆成兩個問題，請醫師選一個先做。 |
| `pubmed_client.py` exit 2 | 外部服務失敗。稍後重試一次；仍失敗則在輸出註明「命中數未取得」，照常進入中斷點。 |
| 主檢索式與放寬版皆 0 筆 | 照實寫入 `open_questions`，建議醫師調整 P 或 I 的範圍。 |
