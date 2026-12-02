## 流程

資料來源是司法院的兩個服務，各由一支同步工作處理（詳見下方「資料同步工作」）：

- **每日同步** `npm run sync:daily`：以裁判書開放 API 取得 7 日前異動的裁判書，民事第一審且為房屋租賃糾紛的判決擷取欄位後 upsert；已被撤下的判決連同留言、按讚一起刪除。
- **Delete-Infor 刪除清單** `npm run sync:delete-infor`：依資料開放平臺每月更新的刪除清單，刪除已被撤下、但仍在資料庫中的判決。這是使用規範的義務。
- **每月批次匯入** `npm run sync:monthly`：下載資料開放平臺每月的 RAR 補資料，略過刪除清單上的判決。

每筆判決先以 `classifyRentalDispute` 判斷是否為房屋租賃糾紛（規則見「房屋租賃糾紛判斷規則」），再以 `extractJudgmentFields` 擷取原告、被告、租金、勝敗與城市（規則見「欄位擷取規則」）。

舊的 MongoDB 匯入流程（`npm start`、`src/index.ts` 與 `src/utils` 的下載、同步程式）已移除：它把 MongoDB 的資料寫回 MySQL 時不檢查刪除清單，會讓已依規撤下的判決重新出現。需要時可從 git 歷史取回。

## 房屋租賃糾紛判斷規則

規則在 `src/classifier/rental-dispute-rules.ts`，判斷流程在 `src/classifier/rental-dispute-classifier.ts`。依序檢查，任一項不符就排除：

| 順序 | 條件 | 排除理由代碼 |
|---|---|---|
| 1 | 裁判字號第一段為地方法院（D）或簡易庭（E）的民事（V），例如 `TPDV`、`TPEV` | `not-civil-district-court` |
| 2 | 第一審：字別不含上、抗、再、聲等程序用字 | `not-first-instance` |
| 3 | 文書開頭是判決（含宣示判決筆錄），不是裁定 | `not-judgment` |
| 4 | 有案由 | `missing-title` |
| 5 | 案由不是稅務、票據、工程款、買賣、借貸、繼承、婚姻（含配偶、夫妻、剩餘財產）、土地、車位、勞動等一定無關的類型。案由含遷讓、租金、押金、返還房屋、租賃物等典型租賃字詞時不套用這項排除（例如「給付租金及管理費」「返還房屋及土地」） | `excluded-title` |
| 6 | 案由不是典型租賃案由時，原告主張的核心不是外遇或男女關係（侵害配偶權、明知對方已婚仍與之交往、婚外情、性行為、逾越男女正常社交分際等）。這類案件常提到「承租套房同居」，但不是租賃糾紛。只寫「婚姻關係存續中」「明知原告已婚」不算，房東也會寫「原告與配偶於婚姻關係存續中購置系爭房屋，出租予被告」 | `excluded-claim` |
| 7 | 兩造之間有租賃關係，例如「被告向原告承租」「出租予被告」「兩造簽訂租賃契約」「被告積欠租金」（不算的寫法見表格下方）。案由不是典型租賃案由（例如損害賠償、不當得利）時，必須出現在「原告主張」開頭 600 字內，而且要看得出租約的兩方就是原告與被告（見表格下方） | `no-lease-between-parties` |
| 8 | 租賃標的是房屋，而不是土地、停車位、車輛、設備、攤位 | `non-housing-lease` |
| 9 | 找得到租賃標的 | `no-housing-subject` |

案由不是典型租賃案由時，第 7 項要符合下列任一種寫法：

- 寫出租約雙方或租約本身：「被告向原告承租」「原告自110年1月1日起承租被告…房屋」「被告2人於…承租原告所有房屋」「將房屋出租被告」「兩造簽訂（簽定、訂定）租賃契約／租賃合約／轉租契約」「和原告簽定承租…房屋之租賃契約」「與被告就系爭房屋，成立租賃契約」「兩造前有房屋租賃契約關係」「兩造為出租人與承租人關係」「系爭租約」。同一短句接隔壁、樓上、旁邊等用字的是鄰居的房屋（「承租原告所有○○路00號房屋隔壁之店面」），「承租被告之兄所有房屋」的出租人是被告的家人，都不算。
- 只寫出一方，但同一短句寫出另一方是出租人：「被告前向其承租」「原告向房東即被告承租」「被告係原告所承租房屋之房東」。「被告向其父承租」的其父是第三人，不算。
- 被告欠原告租金：「原告請求被告給付積欠之租金」「被告自110年1月起積欠原告房租」。欠款方看欠租動詞前的當事人。主張提到共有、應有部分時不採用，這類多半是共有人之間分配租金。
- 被告是承租人，且同一句寫出租期、押金、每月租金或兩造合意終止：「被告自109年起承租系爭房屋，租期屆滿後…」。同一句提到隔壁、相鄰、樓上、樓下時不算。
- 同一句把兩造分別寫成承租人與出租人：「原告為系爭房屋之出租人，被告為承租人」。分在不同句時，可能各自和第三人有租約，不算。

「同一句」指同一個句號或分號之間。

只是同一短句同時出現原告與被告不算，例如「被告承租之房屋漏水致原告房屋受損」「被告進入原告承租之房屋竊取財物」。鄰居火災延燒、噪音、漏水、侵入住宅、保險代位求償等案件，兩造之間沒有租約，不收錄。「兩造共同承租」「合租」「分擔（負擔）租金」「原告與被告同住」的兩造是共同承租人或室友，「兩造承租之套房」的兩造是同住的承租人，「兩造與房東簽訂租賃契約」的房東不是當事人，也不算。被告是仲介或代管（「原告經由被告仲介承租」「委託被告管理系爭房屋並代收租金」）時，被告不是房東，也不算。括號常把「被告前（先後於…）承租原告所有房屋」隔開，所以原文與移除括號後的文字都會檢查。

第 7 項以下寫法不算兩造之間的租約：

- 否定或爭執租約的句子，例如「兩造間並無租賃關係」「本件爭點為兩造間是否有租賃關係」「係使用借貸而非租賃」「被告未向原告承租」。「被告迄未向原告給付租金」不是否定租約。
- 和第三人的租約，例如「被告向訴外人／原屋主承租」「債務人將房屋出租予被告」「原告將房屋出租予丙公司」「原告房屋之承租人許某」。
- 「從未給付租金」「無償借住」。
- 「相當（於）（每月）租金之不當得利」。
- 證人證詞中的「伊」指證人，證詞只採用寫明原告、被告的租約。

「伊」在原告主張中指原告，例如「被告向伊承租」「伊將房屋轉租予被告」。

第 8、9 項只看提到租賃的句子，先看租賃動詞的受詞：「承租系爭土地建築房屋」的標的是土地，「承租大樓地下二樓停車位」的標的是停車位，「系爭房屋出租予被告」的標的是房屋。受詞是並列名詞（「土地及房屋」「房屋及車位租賃契約」）時，有房屋就算房屋；「房屋所坐落之土地」算土地、「土地上之房屋」算房屋。找不到受詞時才看整句提到的標的，再來是「系爭○○」定義詞，最後才參考案由。描述兩造租約的句子優先，避免被告與第三人的土地租約蓋過兩造之間的房屋租約；「土地法第100條」「公寓大廈管理條例」這類法規名稱裡的名詞不算標的。

已知限制：

- 全文只用「甲○○」「乙○○」、沒有寫原告被告的舊判決，可能被排除。
- 第三人沒有標示「訴外人」（例如「被告向甲公司承租」）時，可能被當成兩造之間的租約。
- 房屋與非房屋標的的線索一樣多時保留。
- 判決用真名或公司名稱代替原告、被告（例如「張某與李某簽定租約」），而案由又不是典型租賃案由時，可能被排除。
- 保險公司代位求償時，「原告之被保險人甲○○向被告承租」可能被當成兩造之間的租約。
- 出租人是原告的家人或被繼承人（例如「被告向原告之父即訴外人承租」），或只寫「原告承租之房屋」而沒有寫出租人是誰時，案由又不是典型租賃案由，可能被排除。
- 兩造之間確實有租約、但爭點在別處（例如借款以房屋抵償、管理費代墊）時，仍會收錄。

這套規則參考房屋租賃糾紛的常見請求基礎：民法第 421、440、455 條（租賃）、第 767 條（所有物返還）、第 179 條（相當於租金之不當得利）、土地法第 100 條。舊規則只要全文同時出現「租金」與「房屋」就收錄，會混入拍定人對原屋主、借住親友、車禍損害、土地或停車位租賃等非租屋糾紛。

## 重新檢查已入庫的判決

```bash
npm run reclassify                      # dry-run：只輸出報告，不修改資料
npm run reclassify -- --output=reclassify-report-2026-11.json  # 檔名以 reclassify-report 開頭才會被 git 忽略
npm run reclassify -- --apply           # 先備份資料庫，確認報告後才執行
```

報告會列出每筆不符合判決的 ID、案由與理由。`--apply` 只刪除不符合且沒有會員留言或按讚的判決，有留言或按讚的會列在 `protectedIds` 交由人工確認。

## 欄位擷取規則

`extractJudgmentFields(全文, JID)`（`src/judgment/extract-fields.ts`）擷取下列欄位，找不到的欄位存成 NULL；沒有租金的判決仍會入庫。

| 欄位 | 規則 |
|---|---|
| `plaintiff`、`defendant` | 只讀判決開頭的當事人欄位（「上列當事人間」或「主文」之前），取第一位原告、被告。略過代理人；去掉住址、送達處所、括號內與「原名：」的更名說明；逐字隔開的姓名（「丙 ○ ○」）會接起來；「原告即反訴被告」換行寫的也讀得到。沒有原告、被告標籤時，才用「聲請人／相對人」，再沒有才用「反訴被告／反訴原告」 |
| `win` | 依主文判斷，反訴的主文不列入；只有移送、和解終結等程序結果時存 NULL。准許原告請求（給付、遷讓、確認等）且沒有駁回其餘請求：原告勝訴。原告之訴全部駁回，或主文命原告給付：被告勝訴。一部勝訴時，命被告遷讓或返還房屋算原告勝訴，否則看訴訟費用比例（支援分數、百分比、金額），負擔六成以上的一方敗訴，四到六成之間算原告勝訴。沒有主文時才只看訴訟費用 |
| `rent` | 依可信度分層比對：先找約定的每月租金（「每月租金」「租金每月」「每月1日前繳付租金」「以每月…元之租金出租」），再找「租金…元，每月…給付」、同一句中「租金…每月…元」，最後才用主文的「按月給付」或「以每月…元計算」。金額支援國字、千分位、全形數字、「1.5萬」；排除欠款總額（「3個月租金共計」「積欠數月租金」）、押金、管理費、違約金，且只接受 1,000 到 1,000,000 元 |
| `city` | 依 JID 前三碼的法院代碼，簡易庭對應到所在縣市（例如新店簡易庭 `STE` 為新北、中壢簡易庭 `CLE` 為桃園）；代碼不明時才看全文開頭的法院名稱 |

規則改版後，用 `reextract` 重新計算已入庫的判決：

```bash
npm run reextract                       # dry-run：只輸出報告，不修改資料
npm run reextract -- --output=reextract-report-2026-11.json  # 檔名以 reextract-report 開頭才會被 git 忽略
npm run reextract -- --apply            # 先備份資料庫，確認報告後才執行
```

報告列出各欄位的變動數（`found` 新找到、`changed` 改變、`cleared` 清空）、每類的抽樣，以及完整的變動清單。

## 資料同步工作

三個工作都只把房屋租賃糾紛判決（`classifyRentalDispute`）寫入 `judicialFileset`，同一 JID 以新內容覆蓋舊內容；不寫入 `district`。每次執行結束會輸出 JSON 摘要。程式在 `src/judicial/`（API 用戶端、CSV、RAR）、`src/sync/`（流程邏輯），腳本在 `src/scripts/sync-*.ts`。

刪除分兩種：

- **司法院移除**（Delete-Infor 清單、JDoc 回覆「查無資料…已從系統移除」）：法律義務，一定刪除。每批一個交易，先刪 `likes`、`comments` 中該判決的資料，再刪判決，摘要會列出刪除的留言、按讚數。
- **不再判定為租賃糾紛**（每日同步重新取得的判決）：與 `reclassify` 相同，只刪除沒有留言、按讚的判決，有的列在 `protectedNotRental`。

### 每日同步 `npm run sync:daily`

使用裁判書開放 API（`https://data.judicial.gov.tw/jdg/api`，帳密同資料開放平臺）：

1. `Auth` 取得 Token（有效 6 小時；回傳「驗證失敗」時重新驗證一次）。
2. `JList` 取得 7 日前異動的 JID。
3. 先以 JID 篩出地方法院／簡易庭民事第一審（法院代碼 `??DV`、`??EV`，字別不含上、抗、再等）。
4. 依序呼叫 `JDoc`（每筆間隔 `--delay-ms`，預設 300 毫秒）：已移除則刪除；是租賃糾紛則 upsert；不是則依上述規則刪除舊資料。
5. JDoc 對部分判決固定回「並未將物件參考設定為物件的執行個體。」（多為調解、保護令與不公開的案件；實測抽樣 11 筆，數分鐘後重抓結果相同），這類判決計入 `unavailable`，不寫入、不刪除，也不算失敗。除非之後又出現在 JList，每日同步不會再抓這些判決；每月的 RAR 若有收錄，仍會由每月匯入處理。`unavailable` 多於成功取得的 `fetched` 時，多半是 JDoc 整體異常，結束代碼為 1。
6. 網路錯誤與 5xx 最多重試 3 次（間隔遞增）。單筆失敗不影響其他判決，列在 `failures`（最多 100 筆，總數看 `errors`），有失敗時結束代碼為 1。

實測（2026-11-27）：JList 5,047 筆，預先篩選後 2,828 筆，JDoc 平均每筆約 3.3 秒，約 2 小時 40 分跑完；其中 429 筆屬於上述無法取得全文的情況。

API 只在每日 00:00–06:00（Asia/Taipei）服務。不在這個時段時腳本會說明原因並以結束代碼 0 結束；執行到 06:00 時停止，未處理的筆數記在 `skippedAfterServiceWindow`。

```bash
npm run sync:daily                     # 正式執行
npm run sync:daily -- --dry-run        # 不寫入資料庫（仍會讀取資料庫判斷哪些判決存在）
npm run sync:daily -- --delay-ms=500
```

### Delete-Infor 刪除清單 `npm run sync:delete-infor`

從資源清單找標題含 `Delete-Infor` 的 CSV 資料集（fileSetId 會隨更新改變），以會員 Token 下載，解析 `刪除日期,裁判日期年月,法院名稱,裁判ID`（UTF-8 BOM、CRLF、JID 以雙引號包住），每 500 筆查詢一次資料庫，存在的判決一律刪除。這是法律義務，預設直接刪除；`--dry-run` 只列出 `presentIds`。

清單中有少數 ID 缺少最後的檢查單號（例如 `TPSM,93,台上,9326,20040116`），程式仍以原字串比對，並列在 `incompleteIds` 供人工確認。解析不到任何 ID，或 CSV 的雙引號位置不正確（清單可能錯位、不完整）時直接失敗，不會當成沒有要刪除的判決。

```bash
npm run sync:delete-infor
npm run sync:delete-infor -- --dry-run
```

### 每月批次匯入 `npm run sync:monthly`

補資料用：資源清單中每月一個 RAR 資料集（標題如 `202609裁判書--(20261116Update)`，約 200–260 MB）。RAR 內的結構是 `YYYYMM/法院名稱＋類別/JID.json`，例如 `202609/臺北簡易庭民事/TPEV,115,北簡,9567,20260915,1.json`。程式只解出檔名 JID 為地方法院／簡易庭民事第一審的項目（202609 共 96,509 筆中約 44,720 筆），以檔案模式解壓（不會把整個 RAR 讀進記憶體），每讀完一筆就刪除，再分類並每 200 筆 upsert 一次。每個月份處理完（含失敗）都會刪除下載的 RAR 與解出的檔案。

匯入前會先下載 Delete-Infor 刪除清單，已被司法院撤下的裁判書不會寫回資料庫（列在 `removed`）。清單上的 ID 一律比對完全相同的 JID；只缺檢查單號、其餘五段齊全的 ID 另外比對開頭相同的 JID。清單下載或解析失敗時整個匯入不執行。

月份各自獨立，某個月失敗不影響其他月份（結束代碼為 1），重新執行只會覆蓋相同 JID。

```bash
npm run sync:monthly -- --month=202609
npm run sync:monthly -- --from=202212 --to=202609
npm run sync:monthly -- --month=202609 --dry-run   # 不寫入資料庫
```

暫存檔放在系統暫存資料夾，可用 `TMPDIR=/data/tmp npm run sync:monthly ...` 指定，每個月份需要約 300 MB。

同步與維護腳本（`sync:*`、`reclassify`、`reextract`）遇到未知的參數會直接失敗，避免打錯的 `--dryrun` 被忽略而真的寫入或刪除。

### 部署（Ubuntu 主機）

連司法院的請求必須從台灣發出。司法院的資料開放平臺（`opendata.judicial.gov.tw`）與裁判書開放 API（`data.judicial.gov.tw`）擋境外 IP：2026-11-27 實測，從 AWS 東京（ap-northeast-1）連線會逾時，從 AWS 台北（ap-east-2）可以正常連線。

主機在台灣時直接連線，部署前先在主機上確認：

```bash
curl -sS -o /dev/null -m 20 -w '%{http_code}\n' https://opendata.judicial.gov.tw/data/api/rest/categories/051/resources   # 應為 200
```

主機不在台灣時，改由 AWS 台北的轉送函式發出請求，見「主機不在台灣時：經由台北的轉送函式」。

```bash
git clone https://github.com/luckstar77/crawl-judicial-cases.git
cd crawl-judicial-cases
npm ci --omit=dev   # 只裝執行需要的套件（ts-node、typescript 屬於執行期依賴）
mkdir -p logs
# 建立 .env 並 chmod 600：JUDICIAL_ACCOUNT、JUDICIAL_PWD、MYSQL_USER、MYSQL_PASSWORD（見「環境變數」）
```

更新時執行 `git pull && npm ci --omit=dev`。型別檢查由 CI 負責，主機上以 `TS_NODE_TRANSPILE_ONLY=true` 執行，可省下記憶體與啟動時間。

資料庫帳號只需要 `rental` 的 `judicialFileset`、`comments`、`likes` 三張表的 SELECT、INSERT、UPDATE、DELETE 權限。

### 建議的 crontab（Ubuntu）

主機時區可能是 UTC。先用 `timedatectl` 確認；若 cron 支援 `CRON_TZ`，可加上 `CRON_TZ=Asia/Taipei` 改用臺北時間，否則用 UTC 時間（臺北 01:10 = UTC 前一天 17:10；臺北 20 日 01:40 = UTC 19 日 17:40）。

排程透過 `scripts/cron-job.sh` 執行，它會：
- 讓所有工作共用一把 `flock` 鎖依序執行：每月工作等每日同步跑完才開始，避免兩個工作同時佔用記憶體。每日同步約 2 小時 40 分；每月匯入一個月約 1～2 分鐘，記憶體峰值約 240 MB。
- 把工作的 `oom_score_adj` 設為 1000：記憶體不足時，核心會優先結束這個工作，而不是同一台主機上的 MySQL。
- 把輸出附加到 `logs/<日誌名稱>.log`，並記錄開始、結束時間與結束代碼。

`PATH` 要指向主機上的 Node（例如 nvm 安裝的路徑）。

```cron
PATH=/home/ubuntu/.nvm/versions/node/v22.23.5/bin:/usr/bin:/bin
TS_NODE_TRANSPILE_ONLY=true
# 每日臺北 01:10 同步裁判書開放 API（服務時間 00:00–06:00）
10 17 * * * /path/to/crawl-judicial-cases/scripts/cron-job.sh sync-daily sync:daily
# 每月臺北 20 日 01:40 先處理刪除清單，再重新匯入最近 12 個月（13 到 2 個月前）的資料
40 17 19 * * /path/to/crawl-judicial-cases/scripts/cron-job.sh sync-delete-infor sync:delete-infor; /path/to/crawl-judicial-cases/scripts/cron-job.sh sync-monthly sync:monthly -- --from=$(date -d '13 months ago' +\%Y\%m) --to=$(date -d '2 months ago' +\%Y\%m)
```

月份資料集約在兩個月後的中旬發布（2026-11-26 時最新的是 202609，標題為 20261116Update），所以 20 日匯入的最新月份是兩個月前，例如 11 月 20 日匯入到 202609。若當時還沒有發布，摘要會出現 `資源清單中找不到這個月份的 RAR 資料集`，可之後再以 `--month` 補跑。

每月重新匯入最近 12 個月，而不是只匯入兩個月前那一個月：
- 每日同步只處理「7 日前那一天」的異動，哪天沒跑（主機停機、API 異常、超過服務時間），那天的異動就不會再出現在 JList。
- 資料開放平臺每月會重新打包舊月份的 RAR，收進晚公開的判決。重新匯入最近 12 個月，可以把這些判決補回來，不必靠每日同步剛好有跑。
- 匯入以 JID upsert，重跑同一個月只會覆蓋相同判決，不會重複，也不會刪除留言、按讚所參照的判決。原告、被告、租金、縣市、勝敗等欄位會以當下的抽取規則重新寫入；這些欄位都由程式抽取，沒有人工修正的管道。
- 比原本多匯入 11 個月，約多花 10～20 分鐘。

### 補齊歷史資料

資料開放平臺的 RAR 從 199601 起，但地方法院（含簡易庭）民事第一審判決從 200001 才有（199601–199912 的候選數為 0）。第一次部署或發現缺漏時，以一次性的工作補齊；透過 `cron-job.sh` 執行，才會和每日同步共用同一把鎖（若 crontab 設了 `CRON_JOB_LOCK_FILE`，手動執行時也要設成一樣）。

補齊整段歷史要 4 個多小時，請在臺北白天開始（例如 09:00 前後），在 01:10 每日同步之前跑完。每日同步會等鎖，拿到鎖時若已過了大半服務時間（00:00–06:00），剩下的異動會被略過，那天的異動就漏掉了。執行方式：

```sh
nohup ./scripts/cron-job.sh sync-monthly-backfill sync:monthly -- --from=200001 --to=202211 &
```

2026-11-27 補齊 200001–202211 的 275 個月，約 4 小時 20 分，沒有失敗。一個月約 1 分鐘，越近的月份越大：2022 年每個月約 5～6 萬筆候選、180 筆左右租賃糾紛。每年的租賃糾紛判決從 2001 年約 800 筆，逐年增加到 2022 年約 2,000 筆。這段期間主機（2 GB 記憶體）沒有發生記憶體不足。

### 主機不在台灣時：經由台北的轉送函式

在 `.env` 設定 `JUDICIAL_PROXY_FUNCTION` 後，三個同步工作連司法院的請求都交給 AWS 台北（ap-east-2）的 Lambda 函式 `judicial-proxy`，由它從台北發出去再把結果傳回。資料庫、排程與其他流程都不變；沒有設定時維持直接連線。函式在 `proxy-lambda/lambda_function.py`，用戶端在 `src/judicial/http-lambda-proxy.ts`。

- 函式只轉送到上述兩個主機的指定路徑（`ALLOWED_PATHS`），只用 https，不跟隨轉址，也不記錄標頭與內容。司法院新增端點時，要先把路徑加進 `ALLOWED_PATHS` 再重新部署，否則會被拒絕（`ProxyRejectedError`）。
- 函式沒有對外網址，也沒有資源政策：只有帶 `lambda:InvokeFunction` 權限的 IAM 身分能呼叫。主機用執行個體角色的臨時憑證，不需要存取金鑰。
- 檔案下載（刪除清單 CSV、每月 RAR）會先存到同區的 S3 bucket，再以 2 分鐘內有效的網址下載：Lambda 單次回傳上限是 6 MB，而司法院的下載不支援 Range（2026-12-02 實測，帶 `Range` 標頭仍回傳整個檔案）。bucket 不公開，物件由生命週期規則隔天刪除。

部署或更新函式（可重複執行）：

```bash
scripts/deploy-judicial-proxy.sh
```

腳本會建立或更新函式、它的執行角色、暫存用的 bucket，以及主機用的角色與執行個體設定檔 `judicial-proxy-invoker`（只能呼叫這個函式）；最後實際轉送一次，並確認不在清單上的網址會被拒絕。

主機端的設定：

```bash
# 1. 把執行個體設定檔掛到主機，並要求 IMDSv2（在有 AWS 管理權限的電腦上執行）
aws ec2 associate-iam-instance-profile --region <主機所在區域> --instance-id <i-...> --iam-instance-profile Name=judicial-proxy-invoker
aws ec2 modify-instance-metadata-options --region <主機所在區域> --instance-id <i-...> --http-tokens required --http-endpoint enabled

# 2. 在主機的 .env 加上
JUDICIAL_PROXY_FUNCTION=judicial-proxy

# 3. 在主機上確認：會經由轉送函式下載刪除清單，但不修改資料庫
npm run sync:delete-infor -- --dry-run
```

2026-12-02 從本機經轉送函式實測：資源清單與直接連線的結果相同；刪除清單 CSV 與 202609 的 RAR（260 MB，約 37 秒）下載後與直接下載的檔案 SHA-256 相同；函式記憶體峰值 105 MB（配置 256 MB）。

2026-12-03 在台北的主機上經轉送函式跑完每日同步（01:10–03:16）：JList 5,129 筆，預先篩選後 2,400 筆，取得全文 2,049 筆，無法取得全文 351 筆，失敗 0 筆。函式共 2,402 次呼叫，全部回 200，`JDoc` 平均每筆約 2.8 秒，記憶體峰值 52 MB。同一晚先抽 20 筆裁判書，分別經轉送函式與直接連線取得，內容完全相同。

司法院忙碌時 `JDoc` 會很慢：同一晚 00:10–01:30 每筆要 10–37 秒（00:50 前後改用直接連線對照，一樣慢）。所以轉送函式等待司法院回應的時間（`SOCKET_TIMEOUT_SECONDS`）要和直接連線的 `REQUEST_TIMEOUT_MS` 一樣是 60 秒；設得比較短，轉送就會比直接連線多出逾時的失敗。這兩個值算的都是連線沒有動靜的時間；函式另外有整個請求的總時間上限（`REQUEST_BUDGET_SECONDS`，120 秒），用來擋一點一點慢慢送的回應，直接連線沒有這個上限，所以它要比 60 秒寬。

費用：每日同步約 2,800 次呼叫、每次約 3.3 秒，一個月約 7 萬 GB-秒，在 Lambda 每月 40 萬 GB-秒的免費額度內。台北傳回主機的資料按跨區流量計費，每月的 RAR 約 3 GB。

## 環境變數

| 變數 | 預設 | 說明 |
|---|---|---|
| `JUDICIAL_ACCOUNT`、`JUDICIAL_PWD` | — | 司法院資料開放平臺帳密（同步工作必填；裁判書開放 API 也使用同一組） |
| `JUDICIAL_PROXY_FUNCTION` | 未設定（直接連線） | 轉送函式的名稱，例如 `judicial-proxy`。主機不在台灣時設定，見「主機不在台灣時：經由台北的轉送函式」 |
| `JUDICIAL_PROXY_REGION` | `ap-east-2` | 轉送函式所在的 AWS 區域 |
| `MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_USER`、`MYSQL_PASSWORD`、`MYSQL_DATABASE` | `127.0.0.1`、`3306`、`root`、空字串、`rental` | MySQL 連線 |

## 測試

```bash
npm test                # 單元測試
npm run test:coverage   # 覆蓋率（判斷規則、欄位擷取、重新檢查與同步工作），低於 80% 會失敗
npm run typecheck
npm run lint
python3 -m unittest discover -b -s proxy-lambda -p 'test_*.py'   # 轉送函式（只用標準函式庫）
```

`src/db/knex-judgment-store.test.ts` 預設只用記憶體 SQLite。設定 `MYSQL_TEST_DATABASE` 時，會再以正式環境的資料表定義在 MySQL 上跑一次。測試會刪除並重建資料表，所以資料庫名稱必須以 `_test` 結尾：

```bash
docker run -d --name crawl-mysql-test -e MYSQL_ALLOW_EMPTY_PASSWORD=yes -e MYSQL_DATABASE=crawl_test -p 33307:3306 mysql:8.0
MYSQL_TEST_DATABASE=crawl_test MYSQL_TEST_PORT=33307 npm test
```

其他連線設定為 `MYSQL_TEST_HOST`、`MYSQL_TEST_PORT`、`MYSQL_TEST_USER`、`MYSQL_TEST_PASSWORD`，預設為 `127.0.0.1`、`3306`、`root`、空字串。

### CI

GitHub Actions（`.github/workflows/ci.yml`）會在 push 到 master 和每個 pull request 時，以 Node 22 執行 lint、`shellcheck scripts/*.sh`、typecheck，帶著 MySQL 8.0 service 跑覆蓋率測試，並以 Python 跑轉送函式的單元測試。

## 參考第三方 API
- 指定主題分類代碼取得資料源清單 GET https://opendata.judicial.gov.tw/data/api/rest/categories/051/resources
```
response [
    {
        "datasetId": 21736,  // 資料源ID
        "title": "199601",   // 資料源年月份
        "categoryName": "裁判書",
        "filesets": [
            {
                "fileSetId": 30441,  // 檔案ID
                "resourceFormat": "RAR",  // 檔案類型
                "resourceDescription": "199601"
            }
        ]
    },
]
```

---

- 取得會員授權Token POST https://opendata.judicial.gov.tw/api/MemberTokens
```
request {
    "memberAccount": string,  // 帳號
    "pwd": string  // 密碼
}

response {
    "token": string,  // 會員授權Token
    "expires": "2022-11-26T20:43:31.548493+08:00"
}
```

---

- 以URL存取資料 GET https://opendata.judicial.gov.tw/api/FilesetLists/{{fileSetId}}/file
```
header {
    Authorization:  // 帶入會員授權Token
}

request {
    fileSetId: 帶入資料源檔案ID
}

response file
```

## 資料庫
- mysql
  - rental
    - judicial                              // *裁判書內容表*
      - id `string`                         // 裁判書 ID
      - year `string`                       // 年度
      - case `string`                       // 字別
      - no `string`                         // 號次
      - date `string`                       // 裁判日期
      - title `string`                      // 裁判案由
      - full `string`                       // 裁判書全文
      - pdf `string`
      - code `string`                       // 裁判法院代碼
      - name `string`                       // 裁判法院名稱
      - serial `string`                     // 裁判書 ID 第六個參數
    - judicialDataset                       // *裁判書資料集表*
      - id `int`                            // 資料集Id
      - title `string`                      // 資料集名稱
      - categoryName `string`               // 主題分類名稱
      - filesets `json`                     // 資料源(此欄位會多筆)
        - fileSetId `int`                   // 資料源Id
        - resourceFormat `string`           // 檔案格式
        - resourceDescription `string`      // 料源描述

## 開發流程
- sudo service mysql start

## 裁判書開放資料說明:

 (1) 裁判書開放API(提供當日7日前之裁判書資料)：
因考慮本院網路頻寬及系統負擔，並避免損及多數一般使用者權益，本 API 提供服務時間為每日凌晨 0 時至 6 時止，其餘時間恕不提供服務。
當系統回傳「{"error":"查無資料，本裁判可能未公開或已從系統移除，若您曾經下載過本裁判，亦請您將其移除！謝謝！"}」，表示該筆裁判書業經本院移除或不再公開，使用者應將先前所取得的裁判書內容刪除，以免損害當事人隱私及權益及違反「司法院開放資料使用規範」。
規格請詳本平臺首頁/最新消息。

 (2) 裁判書開放壓縮檔(按月提供裁判書壓縮檔)：
資料為json格式，並於每月15日至20日期間，產製新月份之壓縮檔、重新打包原有壓縮檔並更新應刪除資訊(Delete-Infor.csv)。
命名規則：以裁判日期之年月命名，例如：202101.rar、202012.rar，若壓縮檔有更新，則檔名後會加上最新異動日期，如：202010--(20201220Update).rar，表示裁判年月為2020年10月的裁判書於2020年12月20日異動更新。
請每個月務必依Delete-Infor.csv異動已拿取之裁判書壓縮檔。
規格請詳本平臺/資料應用/開發指引。

## 參考資料
- [裁判書開放資料說明](https://opendata.judicial.gov.tw/QA)
- [開發指引](https://opendata.judicial.gov.tw/DevelopmentGuide)

## TODO
- 加入張淑晶案例
- 加入自動更新案例

## 裁判書更新時間 2022/02/03