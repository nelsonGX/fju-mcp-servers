# Student Information Platform API map

Web app: https://sis.fju.edu.tw (single-page app, hash routes such as `#/couSearch/basicInfo`, `#/leave/leaveList`).

Status: login form and guest menu checked in a browser on 2026-12-14 without signing in. The paths below
come from reading a public third-party client (baka2496/fju-sis-mcp, last commit 2026-11-30, no license, so
only the API facts are used here, none of its code). **None has been called live from this repo yet.**

| Purpose | Method + path | Notes |
|---|---|---|
| LDAP login | `POST {api}/FjuBase/api/Account/LdapLogin` | JSON `{empNo, password, systemSn: 31}` → `result.auth_token` (JWT), `result.refresh_token` |
| Refresh | `POST {api}/FjuBase/api/Account/RefreshToken?refreshToken=&empNo=` | Bearer current token |
| Profile | `GET {api}/Score/api/GradesInquiry/StuBaseInfo?lcId=` | |
| Grades | `GET {api}/Score/api/GradesInquiry/Grades?LcId=&SortBy=Hy&Descending=true[&Hy=&Ht=]` | |
| Semester rank | `GET {api}/Score/api/GradesInquiry/Rank/Semester` | |
| Registration | `GET {api}/Register/api/NotFile/Info?lcID=` | `result.registerStatus`: 1 = 已完成註冊, null outside the query window (seen live 2026-12-14 for 115-1). The tool then falls back to `isReg` in the enrollment cert list |
| Transcript list | `GET {api}/Score/api/ServiceDeskDigitalDocProvider/GetAllRecordList?stuNo=&lcId=` | |
| Transcript PDF | `GET {api}/Score/api/ServiceDeskDigitalDocProvider/ExportSemeTranscriptFile?hy=&ht=&stuNo=&lcid=&isRanking=` | |
| Enrollment cert terms | `GET {api}/Education/api/OnlineStuStatusCertApply/GetStuInfo?stuNo=&lcId=` | |
| Enrollment cert PDF | `GET {api}/Education/api/OnlineStuStatusCertApply/Download?stuNO=&entAcaYear=&entAcaTerm=&version=1\|2` | 1 = 中文, 2 = English |
| Course search | `GET {api}/FjuCourse/api/CourseStudent/CourseStudentQueryByBasics?Hy=&ScoTyp=100&Ht=&CouCna=&TchCna=&lcid=&sortBy=&descending=false&page=&rowsPerPage=&pageNumber=&pageSize=` | **Checked live 2026-12-14**, no token needed. `ScoTyp` (課程類別) is required; 100 = 一般學期 |
| General-ed search | `GET {api}/FjuCourse/api/CourseStudent/CourseStudentQueryByGDPT?Hy=&ScoTyp=100&GDptGroup=&GDptNo=&DayNgt=&ACTFlag=&Ht=&Lcid=&sortBy=&descending=false&page=&rowsPerPage=&pageNumber=&pageSize=` | **Checked live 2026-12-14**, no token. `GDptGroup` 通識領域: NT, PT, ST, DT (an unknown code is ignored and every course comes back). `GDptNo` 學群 (optional). `DayNgt` 開課部別 D/C/G/T. `ACTFlag` true = 開放選課條 only. 115-1 日間部: NT 51, PT 42 rows |
| General-ed sub-groups | `GET {api}/FjuCourse/api/SelfLearning/SelfLearningGDptNODDL?gdptGroup=&lcId=` | Checked live; `result.result[]` of `{value, label}`, e.g. PTA8 聽覺藝術 |
| Leave types | `GET {leave}/RefList/RefLeave` | |
| Class periods | `GET {leave}/Course/Section` | |
| Leave records | `GET {leave}/StuLeave?hy=&ht=&stuKeyword=&pageNumber=&pageSize=` | |
| Leave hours | `GET {leave}/StuLeave/Stat?Hy=&Ht=&StuNo=` | |
| Leave draft (not exposed) | `POST {leave}/StuLeave`, `{leave}/StuLeave/{sn}/SelCou` | write |
| Leave submit (blocked) | `PUT {leave}/StuLeave/{sn}/Confirm` | final submission, refused by raw_api |

`{api}` = `https://travellerlink.fju.edu.tw`, `{leave}` = `https://explorelink.fju.edu.tw/stuLeave/api`.
`lcId` 1028 = zh-TW, 1033 = en-US. Years are ROC academic years; term 1 = Aug–Jan, term 2 = Feb–Jul.

Responses wrap data as `{"result": ...}`; the client unwraps it.

## To verify on first live run
- [ ] LdapLogin accepts `systemSn: 31` and returns both tokens
- [ ] RefreshToken works and how long each token lasts
- [x] Course search without a token (works; needs ScoTyp)
- [ ] Field names in grades / rank / leave responses, and which ones carry personal data to redact
