import csv
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mod"))
import build_db  # noqa: E402
import minutes  # noqa: E402
import pages  # noqa: E402

NUMBERED = """第１０５回自衛隊員倫理審査会議事録
１  日  時
    令和６年１２月１１日（水）１４時００分～１６時００分
２  場  所
    防衛省 E１棟８階  会議室 C
３  出席者
    （委  員）  太田会長、能勢委員、山宮委員、諏訪委員
    （防衛省）  林服務管理官
４  議  事
(１)  開会の辞
○  太田会長  只今より開催させていただきます。
"""

NESTED = """第５９回再就職等監視分科会  議事要旨
１  会議の日時及び場所
（１）日時
      令和５年１月２７日（金）１０００～１２００
（２）場所
      防衛省Ｅ１棟６階  再就職等監視室
２  出席者
    （分科会委員）
根本分科会長、峰委員、永野委員、森永委員
    （再就職等監察官）
      宮田監察官、一條監察官、鈴木監察官、中村監察官、西畠監察官、藤井監察
官、山中監察官
    （防衛省側）
      渡邊再就職等監視室長ほか
３  議題
（１）第５８回分科会議事録及び議事要旨の確認について
（２）管理職隊員以外の隊員の予備的調査
等の調査状況について
４  審議の概要及び結果
（１）確認された。
"""

INLINE = """第６回処遇・給与部会  議事録
日時：令和７年７月２８日（月）  １３３０〜１５００
場所：防衛省会議室
出席者：（部会委員）井上部会長、浦岡委員、金野委員、
中山委員
        （防衛省）青木人事教育局長、尾山空幕人事教育部長  他
井上部会長の開会の辞に引き続き、防衛省より人事異動者の紹介及び説明を行い、その後、意
見交換。
委員：給付水準の引上げ等については、承知した。
"""


class HeaderTest(unittest.TestCase):
    def test_numbered_sections(self):
        h = minutes.parse_header(NUMBERED)
        self.assertEqual(build_db.parse_date(h["date_raw"])[0], "2024-12-11")
        self.assertEqual(h["time"], "14:00-16:00")
        self.assertEqual(h["place"], "防衛省 E1棟8階 会議室 C")
        self.assertEqual(minutes.split_attendees(h["attendees"]),
                         [("委員", "太田会長"), ("委員", "能勢委員"), ("委員", "山宮委員"), ("委員", "諏訪委員"),
                          ("防衛省", "林服務管理官")])
        self.assertEqual(h["agenda"], "")  # 「議事」は本文の始まり

    def test_nested_numbering_and_wrapped_names(self):
        h = minutes.parse_header(NESTED)
        self.assertEqual(build_db.parse_date(h["date_raw"])[0], "2023-01-27")
        self.assertEqual(h["time"], "10:00-12:00")
        self.assertEqual(h["place"], "防衛省E1棟6階 再就職等監視室")
        names = minutes.split_attendees(h["attendees"])
        self.assertEqual([n for g, n in names if g == "再就職等監察官"][-2:], ["藤井監察官", "山中監察官"])
        self.assertEqual(names[-1], ("防衛省側", "渡邊再就職等監視室長"))
        self.assertEqual(h["agenda"], "(1)第58回分科会議事録及び議事要旨の確認について / "
                                      "(2)管理職隊員以外の隊員の予備的調査等の調査状況について")

    def test_inline_fields_stop_before_the_body(self):
        h = minutes.parse_header(INLINE)
        self.assertEqual(build_db.parse_date(h["date_raw"])[0], "2025-07-28")
        self.assertEqual(h["time"], "13:30-15:00")
        self.assertEqual(h["place"], "防衛省会議室")
        self.assertEqual(minutes.split_attendees(h["attendees"]),
                         [("部会委員", "井上部会長"), ("部会委員", "浦岡委員"), ("部会委員", "金野委員"),
                          ("部会委員", "中山委員"), ("防衛省", "青木人事教育局長"), ("防衛省", "尾山空幕人事教育部長")])

    def test_date_line_under_the_title(self):
        h = minutes.parse_header("第５７回  防衛省\n政策評価に関する有識者会議\n令和８年８月１３日\n午後１時３０分  開会\n○山谷座長  それでは。\n")
        self.assertEqual(build_db.parse_date(h["date_raw"])[0], "2026-08-13")
        self.assertEqual(h["attendees"], "")

    def test_only_the_first_page_is_read(self):
        self.assertEqual(minutes.parse_header("表紙\n\f１ 日時\n令和８年１月５日\n")["date_raw"], "")


class NamesTest(unittest.TestCase):
    def test_names_separated_by_spaces(self):
        raw = "（委  員）\n田内会長  柴山会長代理  石田委員\n（防衛省）\n滝澤長官官房審議官、小杉装備政策部\n長、秋田監察監査・評価官（事務局）\n金山統幕後方計画部長"
        self.assertEqual(minutes.split_attendees(raw),
                         [("委員", "田内会長"), ("委員", "柴山会長代理"), ("委員", "石田委員"),
                          ("防衛省", "滝澤長官官房審議官"), ("防衛省", "小杉装備政策部長"),
                          ("防衛省", "秋田監察監査・評価官(事務局)"), ("防衛省", "金山統幕後方計画部長")])

    def test_one_full_name_per_line(self):
        raw = "（委  員）\n青木  節子（慶應義塾大学大学院教授）\n中西  寛（京都大学大学院教授）"
        self.assertEqual(minutes.split_attendees(raw),
                         [("委員", "青木 節子(慶應義塾大学大学院教授)"), ("委員", "中西 寛(京都大学大学院教授)")])

    def test_bulleted_groups_and_roles_as_labels(self):
        text = ("第５３回テスト有識者会議議事概要\n１．会議概要\n日  時：令和７年８月５日（火）１０００－１１２７\n"
                "開催要領：オンライン会議\n参加者：\n・有識者\n        座長：山谷  清志氏（同志社大学  名誉教授）\n"
                "        委員：佐藤  達夫氏（取締役会長）\n              南島  和久氏（龍谷大学教授）\n"
                "・防衛省（主要な参加者）\n  大臣官房企画評価課長\n  事業監理官（次期戦闘機担当）付技術計画調\n整官\n"
                "    議  題：令和７年度政策評価書（案）\n２．有識者の主なコメント等\n")
        h = minutes.parse_header(text)
        self.assertEqual((h["time"], h["place"], h["agenda"]), ("10:00-11:27", "オンライン会議", "令和7年度政策評価書(案)"))
        self.assertEqual(minutes.split_attendees(h["attendees"]),
                         [("有識者/座長", "山谷 清志氏(同志社大学 名誉教授)"), ("有識者/委員", "佐藤 達夫氏(取締役会長)"),
                          ("有識者/委員", "南島 和久氏(龍谷大学教授)"), ("防衛省(主要な参加者)", "大臣官房企画評価課長"),
                          ("防衛省(主要な参加者)", "事業監理官(次期戦闘機担当)付技術計画調整官")])
        self.assertEqual(minutes.split_name("山谷 清志氏(同志社大学 名誉教授)"), ("山谷", ""))
        self.assertEqual(minutes.split_name("藤井 聡 (京都大学大学院工学研究科教授)[会長]"), ("藤井", "会長"))

    def test_cases_found_by_the_sample_check(self):
        # 空白 1 つで並べた委員
        self.assertEqual([n for _, n in minutes.split_attendees("（委  員）\n田内会長 柴山会長代理 石田委員 片岡委員  清水委員  西谷委員 林委員")],
                         ["田内会長", "柴山会長代理", "石田委員", "片岡委員", "清水委員", "西谷委員", "林委員"])
        # 「山本／委員」の折り返しは区分の見出しではない
        self.assertEqual(minutes.split_attendees("（委員）橋本委員、山本\n委員\n（防衛省）青木課長"),
                         [("委員", "橋本委員"), ("委員", "山本委員"), ("防衛省", "青木課長")])
        # 行頭に折り返された注記は区分の見出しではない。注記（敬称略・五十音順）は名前から落とす
        self.assertEqual(minutes.split_attendees("（防衛省側）中谷防衛大臣、金子防衛大臣政務官\n（途中出席）、若宮防衛大臣補佐官\n（部会委員）井上委員、千葉委員（五十音順）"),
                         [("防衛省側", "中谷防衛大臣"), ("防衛省側", "金子防衛大臣政務官(途中出席)"),
                          ("防衛省側", "若宮防衛大臣補佐官"), ("部会委員", "井上委員"), ("部会委員", "千葉委員")])
        # 上の区分の内訳
        self.assertEqual(minutes.split_attendees("有識者（敬称略）\n黒江 哲郎（座長）\n防衛省側\n内部部局：防衛政策局長、人事教育局長\n航空自衛隊：航空幕僚副長"),
                         [("有識者", "黒江 哲郎(座長)"), ("防衛省側/内部部局", "防衛政策局長"),
                          ("防衛省側/内部部局", "人事教育局長"), ("防衛省側/航空自衛隊", "航空幕僚副長")])
        # 見出しと同じ行に、間を空けて内容が続く
        h = minutes.parse_header("第５回テスト会議 議事要旨\n１．日 時    令和７年４月３日（木）１０：００～１１：３０\n２．場 所    第１省議室\n３．出席者\n有識者\n榊原定征（座長）\n")
        self.assertEqual((h["time"], h["place"]), ("10:00-11:30", "第1省議室"))
        # 役職の読み取り
        self.assertEqual(minutes.split_name("齋野委員(座長)"), ("齋野", "座長"))
        self.assertEqual(minutes.split_name("西田 一平太 座長(笹川平和財団上席研究員)"), ("西田", "座長"))
        self.assertEqual(minutes.split_name("半澤政策参与"), ("", ""))

    def test_cases_found_by_the_second_check(self):
        # ひらがなの艦名を含む行は名前の並び。文になっている行で出席者欄が終わる
        text = ("第４回テスト会議\n１ 日 時 令和７年６月４日（水）１０：００～１２：００\n３ 出席者\n（海上自衛隊）\n"
                "海上幕僚監部指揮通信情報部長、第２潜水隊群司令、\n護衛艦「くまの」艦長、潜水艦「ずいりゅう」艦長ほか\n"
                "事務局より資料の説明を行い、その後、意\n見交換\n")
        self.assertEqual([n for _, n in minutes.split_attendees(minutes.parse_header(text)["attendees"])],
                         ["海上幕僚監部指揮通信情報部長", "第2潜水隊群司令", "護衛艦「くまの」艦長", "潜水艦「ずいりゅう」艦長"])
        # 所属のかっこの中に残る「他」
        self.assertEqual(minutes.split_attendees("【防衛省】\n家護谷  昌徳\n防衛装備庁プロジェクト管理部長  他"),
                         [("防衛省", "家護谷 昌徳(防衛装備庁プロジェクト管理部長)")])

    def test_cross_agency_sample_improvements(self):
        # 1. ＜区分＞（山括弧）と番号付き単一空白見出し「２ 場 所 ...」
        text_angle = (
            "第１回テスト会議 議事要旨\n"
            "１ 日 時 令和8年11月4日（水） 10:00～11:00\n"
            "２ 場 所 文部科学省15階 15F特別会議室\n"
            "３ 出席者\n"
            "＜議長＞\n貴田 仁郎 内閣官房内閣審議官\n"
            "＜有識者委員＞（敬称略）\n川本 哲郎（座長）\n"
            "＜オブザーバー＞\n栗原 潔 文部科学省参事官\n"
            "４ 議事要旨\n"
        )
        h1 = minutes.parse_header(text_angle)
        self.assertEqual(h1["place"], "文部科学省15階 15F特別会議室")
        self.assertEqual(
            minutes.split_attendees(h1["attendees"]),
            [
                ("議長", "貴田 仁郎 内閣官房内閣審議官"),
                ("有識者委員", "川本 哲郎(座長)"),
                ("オブザーバー", "栗原 潔 文部科学省参事官"),
            ],
        )

        # 2. 「日時・場所」複合見出し・和文時刻（午前/午後）・省略文言・⚫本文侵入停止
        text_combo = (
            "第5回会議 議事要旨\n"
            "日時・場所\n"
            "令和6年7月14日（月）午前9時30分から午前11時30分まで\n"
            "中央合同庁舎4号館共用第1特別会議室\n"
            "出席者\n"
            "石破内閣総理大臣、小林内閣広報官\n"
            "⚫ 橘内閣官房副長官から、\n"
            "・ 議論の内容について発言があった。\n"
        )
        h2 = minutes.parse_header(text_combo)
        self.assertEqual(h2["time"], "09:30-11:30")
        self.assertEqual(h2["place"], "中央合同庁舎4号館共用第1特別会議室")
        self.assertEqual(
            minutes.split_attendees(h2["attendees"]),
            [("", "石破内閣総理大臣"), ("", "小林内閣広報官")],
        )
        self.assertEqual(minutes.split_attendees("開催要領のとおりにつき省略"), [])

        # 3. 公益代表/労働者代表/使用者代表（字間空白あり含む）と (1)/(2) 見出し
        raw_tri = (
            "公 益 代 表 委 員\n奥宮委員、川田委員\n"
            "労 働 者 代 表 委 員\n井上委員、榎原委員\n"
            "使 用 者 代 表 委 員\n杉崎委員\n"
            "厚 生 労 働 省\n坂口局長\n"
        )
        self.assertEqual(
            minutes.split_attendees(raw_tri),
            [
                ("公益代表委員", "奥宮委員"), ("公益代表委員", "川田委員"),
                ("労働者代表委員", "井上委員"), ("労働者代表委員", "榎原委員"),
                ("使用者代表委員", "杉崎委員"), ("厚生労働省", "坂口局長"),
            ],
        )
        raw_ppc = "（１）会長及び会員\n宍戸会長、石井会長代理\n（２）個人情報保護委員会\n手塚委員長、佐脇事務局長\n"
        self.assertEqual(
            minutes.split_attendees(raw_ppc),
            [
                ("会長及び会員", "宍戸会長"), ("会長及び会員", "石井会長代理"),
                ("個人情報保護委員会", "手塚委員長"), ("個人情報保護委員会", "佐脇事務局長"),
            ],
        )

        # 4. 縦並び名簿に所属内読点が 1 行だけ混じっても全員が 1 行に連結されないこと
        raw_roster = (
            "（構成員）※五十音順、敬称略、○座長\n"
            "阿部 彩\n東京都立大学教授\n"
            "小林 庸平 三菱UFJリサーチ主任研究員\n"
            "○貞広 斎子 千葉大学教授\n"
            "（ゲスト）\n"
            "河野 龍太郎\nBNPパリバ証券 経済調査本部長、チーフエコノミスト\n"
            "安田 洋祐\n大阪大学大学院教授\n"
        )
        att_roster = minutes.split_attendees(raw_roster)
        self.assertEqual([g for g, _ in att_roster], ["構成員", "構成員", "構成員", "ゲスト", "ゲスト"])
        self.assertTrue(att_roster[0][1].startswith("阿部 彩"))
        self.assertTrue(att_roster[3][1].startswith("河野 龍太郎"))
        self.assertTrue(att_roster[4][1].startswith("安田 洋祐"))

    def test_weekday_check(self):
        self.assertEqual(minutes._weekday_mismatch("2024-10-22", "令和６年１０月２２日（金）１４：００～"), "火")
        self.assertEqual(minutes._weekday_mismatch("2024-12-11", "令和６年１２月１１日（水）"), "")

    def test_split_name(self):
        self.assertEqual(minutes.split_name("太田会長"), ("太田", "会長"))
        self.assertEqual(minutes.split_name("柴山会長代理"), ("柴山", "会長代理"))
        self.assertEqual(minutes.split_name("根本分科会長"), ("根本", "分科会長"))
        self.assertEqual(minutes.split_name("青木 節子(慶應義塾大学大学院教授)"), ("青木", ""))
        self.assertEqual(minutes.split_name("林服務管理官"), ("", ""))
        self.assertEqual(minutes.split_name("防衛装備庁 滝澤長官官房審議官"), ("", ""))

    def test_time(self):
        self.assertEqual(minutes.parse_time("令和８年７月８日（水）  ０９：４０～１５：００"), "09:40-15:00")
        self.assertEqual(minutes.parse_time("令和５年２月７日（火）"), "")


class ApplyMinutesTest(unittest.TestCase):
    ROOT = "/j/policy/agenda/meeting/"
    COUNCILS = [{"council_id": "x", "section": "", "name": "テスト審議会", "link": ROOT + "x/index.html",
                 "note": "", "first_seen": ""}]
    HTML = ("<html><body><h1>テスト審議会</h1><h3>委員</h3><table><tr><th>氏名</th><th>職名等</th></tr>"
            "<tr><td>◎太田 達也</td><td>教授</td></tr></table>"
            "<ul><li><a href='pdf/giji_105.pdf'>第105回テスト審議会議事録</a></li>"
            "<li><a href='pdf/giji_104.pdf'>第104回テスト審議会議事録</a></li></ul></body></html>")

    def build(self, texts, html=None):
        """texts は {ファイル名: 本文}。本文のある PDF として扱う。"""
        url = self.ROOT + "x/index.html"
        b = build_db.Builder(build_db.Councils(self.COUNCILS), {url})
        b.page(url, pages.parse(html or self.HTML, url))
        build_db.finish(b)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            rows = []
            for name, body in texts.items():
                (repo / name).write_text(body, encoding="utf-8")
                rows.append({"url": f"https://www.mod.go.jp{self.ROOT}x/pdf/{name.replace('.txt', '.pdf')}", "text": name})
            with (repo / "texts.csv").open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["url", "text"])
                w.writeheader()
                w.writerows(rows)
            build_db.apply_minutes(b, repo / "texts.csv", repo)
        return b

    def test_date_and_attendance_are_filled_from_the_text(self):
        b = self.build({"giji_105.txt": NUMBERED})
        m = {m["meeting_id"]: m for m in b.meetings}
        self.assertEqual((m["x#105"]["date"], m["x#105"]["time"], m["x#105"]["found_by"]),
                         ("2024-12-11", "14:00-16:00", "link+pdf"))
        self.assertEqual((m["x#104"]["date"], m["x#104"]["found_by"]), ("", "link"))
        first = b.attendance[0]
        self.assertEqual((first["meeting_id"], first["group"], first["name_raw"], first["surname"], first["role"]),
                         ("x#105", "委員", "太田会長", "太田", "会長"))
        # 名簿にいる太田は氏名の分かる人物に、いない委員は会議体ごとの仮の人物に、省側は結び付けない
        self.assertEqual([(a["person_id"], a["person_basis"]) for a in b.attendance],
                         [("太田達也", "surname"), ("x:能勢", "surname_only"), ("x:山宮", "surname_only"),
                          ("x:諏訪", "surname_only"), ("", "")])
        people = {p["person_id"]: p for p in b.persons}
        self.assertEqual((people["太田達也"]["name"], people["太田達也"]["roster_councils"], people["太田達也"]["n_meetings"],
                          people["太田達也"]["first_date"]), ("太田 達也", "x", 1, "2024-12-11"))
        self.assertEqual(b.members[0]["person_id"], "太田達也")

    def test_date_only_row_is_merged_once_the_text_gives_the_date(self):
        html = ("<html><body><h1>テスト審議会</h1><table><tr><th>年月日</th><th>議題</th></tr>"
                "<tr><td>R6.12.11</td><td>会長の互選等について</td></tr>"
                "<tr><td>R3.4.15</td><td>運営規則について</td></tr></table>"
                "<p><a href='pdf/giji_105.pdf'>第105回テスト審議会議事録</a></p></body></html>")
        before = self.build({}, html)
        self.assertEqual([m["meeting_id"] for m in before.meetings], ["x#105", "x@2021-04-15", "x@2024-12-11"])
        b = self.build({"giji_105.txt": NUMBERED}, html)
        self.assertEqual([(m["meeting_id"], m["date"], m["agenda"], m["n_documents"], m["found_by"]) for m in b.meetings],
                         [("x#105", "2024-12-11", "会長の互選等について", 1, "table+link+pdf"), ("x@2021-04-15", "2021-04-15", "運営規則について", 0, "table")])
        self.assertEqual({a["meeting_id"] for a in b.attendance}, {"x#105"})

    def test_text_for_another_meeting_is_not_applied(self):
        b = self.build({"giji_104.txt": NUMBERED})  # 第104回のリンク先の表題が第105回
        self.assertEqual(b.attendance, [])
        self.assertEqual(len(b.warnings), 1)


if __name__ == "__main__":
    unittest.main()
