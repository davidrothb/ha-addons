"""The part of the 金華47 menu the breakfast page offers: every set (套餐), a few drinks and the extras (單點 and drinks on their own).

The iding menu is one big normalized document (entrees, collections, options and
option items referring to each other by index). build_menu() picks out what the
page needs and keeps the indexes; cart_items() turns saved choices back into
iding cart items.
"""

import re
import unicodedata

STORE = "af0f1c4c"

SET_SUBCATEGORY = "套餐"
MAIN_COLLECTION = "主餐"
DRINK_COLLECTION = "飲料"
# What can be ordered on its own, {subcategory: group on the page}.
EXTRAS_SUBCATEGORIES = {"單點": "food", "飲料": "drink", "咖啡": "coffee"}
HIDDEN_OPTIONS = ("外帶杯",)  # takeaway cup: not asked, left at iding's default like with the sets
NO_SET = "none"  # a choice's "set" when it is extras only; its drink, temp and size are None

# Drinks offered with a set, in the order the page lists them: {Chinese name: (label, what it is)}.
DRINKS = {
    "紅茶": ("Black tea", "černý čaj"),
    "檸檬紅茶": ("Lemon black tea", "černý čaj s citronem"),
    "奶茶": ("Milk tea", "černý čaj s mlékem"),
    "無糖綠茶": ("Sugar free green tea", "zelený čaj bez cukru"),
    "冬瓜茶": ("Winter melon tea", "sladký nápoj z voskové tykve, jen studený"),
    "冬瓜綠茶": ("Winter melon green tea", "zelený čaj s voskovou tykví, jen studený"),
    "冬瓜檸檬": ("Winter melon lemon", "nápoj z voskové tykve s citronem"),
    "可樂": ("Coke", "Coca-Cola"),
    "鮮奶(冰)": ("Fresh milk", "čerstvé mléko, jen studené"),
}

# Czech names of the sets; a set missing here shows its Chinese name.
SET_LABELS = {
    "雞腿套餐": "Kuřecí stehno",
    "吃飽飽套餐": "Velký sytý set",
    "中式套餐": "Čínský set",
    "樂活套餐": "Lehký set",
    "兒童套餐": "Dětský set",
    "黑豬丹麥套餐": "Dánský toast s vepřovým",
    "法式套餐": "Francouzský toast",
    "牛肉堡套餐": "Hovězí burger",
    "軟法套餐": "Bageta s omeletou",
    "蘑菇麵套餐": "Nudle s houbovou omáčkou",
    "黑胡椒套餐": "Nudle s černým pepřem",
    "炸醬麵套餐": "Nudle zhajiang",
    "炸醬麵(小)套餐": "Nudle zhajiang, malé",
}

# Extras (單點) offered after the set, ordered on their own at their default options
# (default sauce, no egg added): {Chinese name: Czech label}. One missing here shows its Chinese name.
EXTRA_LABELS = {
    "荷包蛋": "Sázené vejce",
    "散蛋": "Míchaná vejce",
    "蔥蛋": "Omeleta s cibulkou",
    "玉米蛋": "Omeleta s kukuřicí",
    "歐姆蛋": "Omeleta",
    "薯餅(片)": "Bramborák",
    "熱狗(4條)": "4 párečky",
    "熱狗滾蛋": "Párečky ve vejci",
    "餐包(2個)": "2 housky",
    "小雞球": "Kuřecí kuličky",
    "雞塊": "Kuřecí nugetky",
    "薯條": "Hranolky",
    "鮮炸杏鮑菇": "Smažené hlívy",
    "蘿蔔糕一片": "Ředkvový koláč, plátek",
    "蘿蔔糕": "Ředkvový koláč",
    "薯餅起司蛋": "Bramborák se sýrem a vejcem",
    "蔥抓餅": "Listová placka s cibulkou",
    "蔥油餅": "Cibulová placka",
    "地瓜拉餅": "Batátová placka",
    "火腿": "Šunka",
    "培根": "Slanina",
    "香雞": "Kuřecí plátek",
    "肉排": "Masová placička",
    "豬排": "Vepřový řízek",
    "蝦排": "Krevetová placka",
    "卡拉雞腿": "Smažené kuřecí stehno",
    "牛肉": "Hovězí",
    "薄皮豬排": "Tenký vepřový řízek",
    "自製雞腿": "Domácí kuřecí stehno",
}

# Drinks ordered on their own besides those in DRINKS, in the same form.
MORE_DRINKS = {
    "奶綠(無糖)": ("Green milk tea", "zelený čaj s mlékem, bez cukru"),
    "鮮奶茶": ("Fresh milk tea", "černý čaj s čerstvým mlékem"),
    "鮮奶綠(無糖)": ("Fresh milk green tea", "zelený čaj s čerstvým mlékem, bez cukru"),
    "豆漿": ("Soy milk", "sójové mléko"),
    "無糖豆漿": ("Sugar free soy milk", "sójové mléko bez cukru"),
    "紅茶豆漿": ("Black tea soy milk", "černý čaj se sójovým mlékem"),
    "薏仁漿": ("Job's tears milk", "nápoj ze slzovky (podobná kroupám)"),
    "冬瓜鮮奶": ("Winter melon milk", "nápoj z voskové tykve s čerstvým mlékem"),
    "可可": ("Cocoa", "kakao"),
    "調味乳(瓶裝)": ("Flavoured milk", "ochucené mléko v lahvi"),
    "玉米濃湯(冬季)": ("Corn soup", "kukuřičný krém, jen v zimě"),
    "美式咖啡": ("Americano", "černá káva"),
    "特調咖啡": ("House coffee", "káva podle receptu obchodu"),
    "鴛鴦": ("Coffee with tea", "káva s čajem"),
    "拿鐵": ("Latte", "káva s mlékem"),
}

# Options of the extras: {option name: Czech label}; an unknown one shows its Chinese name.
EXTRA_OPTION_LABELS = {
    "A醬料": "Omáčka",
    "醬料": "Omáčka",
    "蛋半熟": "Žloutek naměkko",
    "是否加蛋": "Vejce navíc",
    "加辣": "Pálivé",
    "不起司": "Bez sýra",
    "容量": "Velikost",
    "溫度": "Teplota",
    "甜度": "Sladkost",
    "奶": "Mléko",
    "口味": "Příchuť",
    "不胡椒": "Bez pepře",
}
# Their items: {item name: (label on the button, words in the order text)}. Yes/no options have
# items x / o: the button says Ne / Ano and the text is the option's own entry in EXTRA_FLAG_TEXTS.
EXTRA_ITEM_LABELS = {
    "不醬料": ("Bez", "bez omáčky"),
    "加蒜蓉醬": ("Česneková", "česneková omáčka"),
    "加油膏": ("Sladká sójová", "sladká sójová omáčka"),
    "加番茄醬": ("Kečup", "kečup"),
    "加胡椒粉": ("Pepř", "pepř"),
    "不加蛋": ("Ne", "bez vejce"),
    "加荷包蛋": ("Sázené", "se sázeným vejcem"),
    "加半熟蛋": ("Naměkko", "s vejcem naměkko"),
    "加散蛋": ("Míchané", "s míchaným vejcem"),
    "加蔥蛋": ("S cibulkou", "s vejcem s cibulkou"),
    "中": ("Malé", "malé"),
    "大": ("Velké", "velké"),
    "冰": ("S ledem", "s ledem"),
    "少冰": ("Méně ledu", "méně ledu"),
    "涼": ("Chladné bez ledu", "chladné bez ledu"),
    "溫": ("Teplé", "teplé"),
    "熱": ("Horké", "horké"),
    "正常甜": ("Sladké", "sladké"),
    "半糖": ("Půl cukru", "půl cukru"),
    "無糖": ("Bez cukru", "bez cukru"),
    "全奶": ("S mlékem", "s mlékem"),
    "半奶": ("Půl mléka", "půl mléka"),
    "去奶": ("Bez mléka", "bez mléka"),
    "巧克力": ("Čokoláda", "čokoláda"),
    "草莓": ("Jahoda", "jahoda"),
    "麥芽": ("Slad", "slad"),
    "果汁": ("Ovocné", "ovocné"),
    "x": ("Ne", ""),
    "o": ("Ano", ""),
}
EXTRA_FLAG_TEXTS = {"蛋半熟": "žloutek naměkko", "加辣": "pálivé", "不起司": "bez sýra", "不胡椒": "bez pepře"}

# Sets shown first, in the section "Oblíbené" (in this order).
FAVORITES = ("黑豬丹麥套餐", "炸醬麵套餐", "法式套餐")

# Parts of the set descriptions on iding ("自製雞腿+蒜香軟法+時蔬"); an unknown part stays in Chinese.
CONTENTS = {
    "自製雞腿": "domácí kuřecí stehno",
    "蒜香軟法": "česneková bageta",
    "時蔬": "zelenina",
    "炸醬麵加蛋": "nudle zhajiang s vejcem",
    "薄皮豬排": "tenký vepřový řízek",
    "蘿蔔糕": "ředkvový koláč",
    "蔥蛋": "omeleta s jarní cibulkou",
    "起司": "sýr",
    "豬排": "vepřový řízek",
    "薯餅起司蛋": "bramborák se sýrem a vejcem",
    "生菜沙拉(小)": "malý salát",
    "二個餐包": "dvě housky",
    "薯條": "hranolky",
    "四塊雞塊": "4 kuřecí nugetky",
    "草莓吐司": "toast s jahodovou marmeládou",
    "黑胡椒豬排丹麥土司": "dánský toast s vepřovým řízkem na černém pepři",
    "起司法式吐司": "francouzský toast se sýrem",
    "玉米蛋生菜沙拉": "salát s kukuřicí a vejcem",
    "牛肉堡抹花生": "hovězí burger s arašídovým máslem",
    "歐姆蛋軟法": "bageta s omeletou",
    "酥炸杏鮑菇": "smažené hlívy",
    "蘑菇麵": "nudle s houbovou omáčkou",
    "黑胡椒麵": "nudle s černým pepřem",
    "炸醬麵": "nudle zhajiang",
    "小炸醬麵": "malé nudle zhajiang",
    "蛋": "vejce",
}


def contents(note: str | None) -> str:
    """Czech version of an iding set description, part by part."""
    parts = [p.strip() for p in (note or "").replace("＋", "+").split("+") if p.strip()]
    return ", ".join(CONTENTS.get(p, p) for p in parts)


# Drink options: temperature 溫度 (cold = 冰 iced, hot = 溫 warm, the one before 熱 hot)
# and size 容量 (small = 中, large = 大).
TEMPERATURE = ("溫度", {"iced": "冰", "hot": "溫"})
SIZE = ("容量", {"small": "中", "large": "大"})


def option_price(option: dict, item: dict) -> int:
    """What picking item in option adds: the item's own price, and for a yes/no option
    (item o, boolean_value 1) the option's price, e.g. 不起司 o (no cheese) -5."""
    return (item.get("price") or 0) + ((option.get("price") or 0) if item.get("boolean_value") else 0)


def extra_entries(choice: dict) -> list[dict]:
    """The extras of a saved choice as [{"index", "options": {option index (str): item index}, "quantity"}]
    (quantity may be missing in older picks: 1)."""
    return [{"index": e, "options": {}} if isinstance(e, int) else e for e in choice.get("extras") or []]


def extra_key(entry: dict) -> tuple:
    """Equal extras (same entree, same options) share a cart item."""
    return entry["index"], tuple(sorted((str(k), v) for k, v in (entry.get("options") or {}).items()))


def photo_url(menu: dict, entree: dict) -> str | None:
    """iding's photo of an entree, or None. Like the site, the .webp next to the .jpg (a third of the size)."""
    base, name = menu.get("photo_url") or "", entree.get("photo") or ""
    if not base.startswith("https://") or not name:
        return None
    return f"{base}/{re.sub(r'[.]jpe?g$', '.webp', name)}"


def extra_quantity(entry: dict) -> int:
    return entry.get("quantity", 1)


def slug(label: str) -> str:
    """"Nudle zhajiang, malé" -> "nudle-zhajiang-male": the file name of a set's own photo."""
    ascii_text = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")


def build_menu(raw: dict, inventory: list | None = None) -> dict:
    """Sets and drinks from an /api/stores/menus response (+ /api/stores/inventories)."""
    menu = raw if "entrees" in raw else raw.get("data") or {}
    entrees = {e["index"]: e for e in menu.get("entrees", [])}
    collections = {c["index"]: c for c in menu.get("collections", [])}
    options = {o["index"]: o for o in menu.get("options", [])}
    items = {i["index"]: i for i in menu.get("option_items", [])}
    sold_out = {i.get("index") for i in inventory or [] if i.get("status") == -1}

    def choice(entree: dict, spec: tuple) -> dict | None:
        """{key: {option, item, price} or None} for one option group; None without the group."""
        option_name, wanted = spec
        group = next(
            (options[o] for o in entree.get("option_indexes", []) if options.get(o, {}).get("name") == option_name),
            None,
        )
        if group is None:
            return None
        by_name = {items[i]["name"]: items[i] for i in group.get("option_item_indexes", []) if i in items}
        return {
            key: {"option": group["index"], "item": by_name[name]["index"], "price": by_name[name].get("price") or 0}
            if name in by_name else None
            for key, name in wanted.items()
        }

    drinks: dict[int, dict] = {}
    sets = []
    subcategory = next((s for s in menu.get("subcategories", []) if s.get("name") == SET_SUBCATEGORY), {})
    for index in subcategory.get("entree_indexes", []):
        combo = entrees.get(index)
        if not combo or combo.get("disabled") or not combo.get("collection_indexes"):
            continue  # the set's main dish entry, not the set itself
        groups = {collections[c]["name"]: collections[c] for c in combo["collection_indexes"] if c in collections}
        main, drink = groups.get(MAIN_COLLECTION), groups.get(DRINK_COLLECTION)
        if not main or not drink:
            continue
        offered = []
        for drink_index in drink.get("entree_indexes", []):
            entree = entrees.get(drink_index) or {}
            if entree.get("name") not in DRINKS or entree.get("disabled"):
                continue
            offered.append(drink_index)
            if drink_index not in drinks:
                temperature = choice(entree, TEMPERATURE)
                drinks[drink_index] = {
                    "index": drink_index,
                    "name": entree["name"],
                    "label": DRINKS[entree["name"]][0],
                    "contents": DRINKS[entree["name"]][1],
                    "extra": entree.get("price_in_collection") or 0,  # added to the set price
                    # No temperature option at all (fresh milk): always cold, nothing to send.
                    "temperature": temperature or {"iced": None, "hot": None},
                    "hot": bool(temperature and temperature["hot"]),
                    "sizes": choice(entree, SIZE) or {"small": None, "large": None},
                    "sold_out": drink_index in sold_out,
                }
        main_index = main.get("default_entree_index")
        label = SET_LABELS.get(combo["name"], combo["name"])
        sets.append({
            "index": index,
            "name": combo["name"],
            "label": label,
            "slug": slug(label),
            "contents": contents(combo.get("photo_note")),
            "favorite": combo["name"] in FAVORITES,
            "price": combo.get("price") or 0,
            "main": {"collection": main["index"], "entree": main_index},
            "drink_collection": drink["index"],
            "drinks": offered,
            "sold_out": index in sold_out or main_index in sold_out,
        })

    # Food first, then drinks: the ones offered with a set in the same order, the rest as on iding.
    offered_extras = []
    for subcategory_name, group_name in EXTRAS_SUBCATEGORIES.items():
        subcategory = next((s for s in menu.get("subcategories", []) if s.get("name") == subcategory_name), {})
        offered_extras += [(entrees.get(i), group_name) for i in subcategory.get("entree_indexes", [])]
    extras = []
    for entree, group_name in offered_extras:
        if not entree or entree.get("disabled") or entree.get("combo_only"):
            continue
        index = entree["index"]
        if group_name == "food":
            label, what = EXTRA_LABELS.get(entree["name"], entree["name"]), ""
        else:
            label, what = DRINKS.get(entree["name"]) or MORE_DRINKS.get(entree["name"]) or (entree["name"], "")
        extra_options = []
        for option_index in entree.get("option_indexes", []):
            option = options.get(option_index)
            if not option or option.get("disabled") or option["name"] in HIDDEN_OPTIONS:
                continue
            group = [items[i] for i in option.get("option_item_indexes", []) if i in items and not items[i].get("disabled")]
            if not group:
                continue
            default = option.get("default_option_index")
            if default not in {i["index"] for i in group}:
                default = group[0]["index"]
            extra_options.append({
                "index": option_index,
                "name": option["name"],
                "label": EXTRA_OPTION_LABELS.get(option["name"], option["name"]),
                "default": default,
                "always_named": option["name"] == "口味",  # a flavour is named in texts even at its default
                # The default first, the rest as on iding.
                "items": [{
                    "index": i["index"],
                    "name": i["name"],
                    "label": EXTRA_ITEM_LABELS.get(i["name"], (i["name"], ""))[0],
                    "text": EXTRA_FLAG_TEXTS.get(option["name"], "") if i.get("boolean_value")
                    else EXTRA_ITEM_LABELS.get(i["name"], ("", i["name"]))[1],
                    "price": option_price(option, i),
                } for i in sorted(group, key=lambda i: i["index"] != default)],
            })
        extras.append({
            "index": index,
            "name": entree["name"],
            "label": label,
            "contents": what,
            "group": group_name,
            # Drinks not offered with a set go under "Další nápoje".
            "more": group_name != "food" and entree["name"] not in DRINKS,
            "price": entree.get("price") or 0,
            "options": extra_options,
            "photo": photo_url(menu, entree),
            "sold_out": index in sold_out,
        })
    drink_order = list(DRINKS)
    extras.sort(key=lambda e: (e["group"] != "food", e["more"], drink_order.index(e["name"])
                               if e["group"] != "food" and not e["more"] else 0))

    order = list(DRINKS)
    return {
        "store": STORE,
        "menu_uuid": menu.get("uuid"),
        "version": menu.get("version"),
        # Favorites first in FAVORITES order, the rest as on iding (sort is stable).
        "sets": sorted(sets, key=lambda s: FAVORITES.index(s["name"]) if s["favorite"] else len(FAVORITES)),
        "drinks": sorted(drinks.values(), key=lambda d: order.index(d["name"])),
        "extras": extras,
    }


def cart_items(raw: dict, picks: list[tuple[dict, int]], extras: list[tuple[dict, int]] | None = None
               ) -> tuple[list[dict], int]:
    """iding cart items for [(choice, quantity)] (the sets) and [(extra entry, quantity)]
    (the extras of everyone together, equal ones summed; entries as extra_entries() gives),
    and our total, from the raw menu.

    Shaped like the items the iding.tw site sends: every option of the main dish and the
    drink is listed, at its default unless it is the chosen temperature or size. An extra
    is a plain entree with every option listed, at the picked item or its default.
    Raises ValueError when a pick no longer fits the menu.
    """
    menu = raw if "entrees" in raw else raw.get("data") or {}
    uuid = menu.get("uuid")
    entrees = {e["index"]: e for e in menu.get("entrees", [])}
    collections = {c["index"]: c for c in menu.get("collections", [])}
    options = {o["index"]: o for o in menu.get("options", [])}
    items = {i["index"]: i for i in menu.get("option_items", [])}

    def ref(index: int, name: str) -> dict:
        return {"index": index, "menu_uuid": uuid, "name": name}

    def entree_options(entree: dict, wanted: dict[str, str], by_index: dict | None = None) -> tuple[list[dict], int]:
        """All options of an entree at their defaults, except wanted {option name: item name}
        and by_index {option index (str): item index}."""
        chosen, extra = [], 0
        for option_index in entree.get("option_indexes", []):
            option = options.get(option_index)
            if not option:
                continue
            group = [items[i] for i in option.get("option_item_indexes", []) if i in items]
            picked = (by_index or {}).get(str(option_index))
            if picked is not None:
                item = next((i for i in group if i["index"] == picked), None)
                if not item:
                    raise ValueError(f"{entree['name']}: volba {option['name']} v menu není")
            elif option["name"] in wanted:
                item = next((i for i in group if i["name"] == wanted[option["name"]]), None)
                if not item:
                    raise ValueError(f"{entree['name']}: volba {option['name']} {wanted[option['name']]} v menu není")
            else:
                item = items.get(option.get("default_option_index")) or (group[0] if group else None)
            if item:
                chosen.append({**ref(option["index"], option["name"]), "option_item": ref(item["index"], item["name"])})
                extra += option_price(option, item)
        return chosen, extra

    def cart_entree(entree: dict, options_: list[dict], quantity: int) -> dict:
        price = entree.get("price") or 0
        return {
            **ref(entree["index"], entree["name"]),
            "entree_enable_point_redeem": 0, "entree_point_discount": 0, "entree_point_redeem": 0,
            "exclude_order_point_gain": 0, "isCartSimpleItem": False, "memo": "",
            "options": options_, "quantity": quantity, "subtotal": price, "total": price * quantity,
        }

    result, total = [], 0
    for choice, quantity in picks:
        combo = entrees.get(choice["set"])
        if not combo:
            raise ValueError("set už v menu není")
        groups = {collections[c]["name"]: collections[c] for c in combo.get("collection_indexes", []) if c in collections}
        main_group, drink_group = groups.get(MAIN_COLLECTION), groups.get(DRINK_COLLECTION)
        drink = entrees.get(choice["drink"])
        if not main_group or not drink_group or not drink or drink["index"] not in drink_group.get("entree_indexes", []):
            raise ValueError(f"{combo['name']}: pití k setu už v menu není")
        main = entrees[main_group["default_entree_index"]]
        main_options, main_extra = entree_options(main, {})
        wanted = {SIZE[0]: SIZE[1][choice["size"]]}
        if any(options.get(o, {}).get("name") == TEMPERATURE[0] for o in drink.get("option_indexes", [])):
            wanted[TEMPERATURE[0]] = TEMPERATURE[1][choice["temp"]]
        drink_options, drink_extra = entree_options(drink, wanted)
        subtotal = (combo.get("price") or 0) + (drink.get("price_in_collection") or 0) + main_extra + drink_extra
        result.append({
            **ref(combo["index"], combo["name"]),
            "entree_enable_point_redeem": 0, "entree_point_discount": 0, "entree_point_redeem": 0,
            "exclude_order_point_gain": 0,
            "collections": [
                {**ref(main_group["index"], main_group["name"]), "quantity": quantity,
                 "entree": cart_entree(main, main_options, quantity)},
                {**ref(drink_group["index"], drink_group["name"]), "quantity": quantity,
                 "entree": cart_entree(drink, drink_options, quantity)},
            ],
            "isCartSimpleItem": False, "memo": "", "quantity": quantity,
            "subtotal": subtotal, "total": subtotal * quantity, "upgrade": False,
        })
        total += subtotal * quantity
    for entry, quantity in extras or []:
        entree = entrees.get(entry["index"])
        if not entree or entree.get("disabled") or entree.get("combo_only"):
            raise ValueError("položka navíc už v menu není")
        extra_options, extra_price = entree_options(entree, {}, entry.get("options"))
        item = cart_entree(entree, extra_options, quantity)
        subtotal = item["subtotal"] + extra_price
        result.append({**item, "subtotal": subtotal, "total": subtotal * quantity})
        total += subtotal * quantity
    return result, total


def describe(menu: dict, choice: dict) -> dict:
    """{"set", "drink", "extras", "text", "short", "price"} for a saved choice, using the page menu from
    build_menu(); short is set + drink + extras without temperature, size and the extras' options (for the TV)."""
    extras = [describe_extra(menu, entry) for entry in extra_entries(choice)]
    extras_text = ", ".join(e["text"] for e in extras)
    if choice["set"] == NO_SET:
        return {
            "set": "Bez setu", "drink": "", "extras": extras_text, "text": extras_text,
            "short": ", ".join(e["label"] for e in extras), "price": sum(e["price"] for e in extras),
        }
    chosen_set = next((s for s in menu["sets"] if s["index"] == choice["set"]), None)
    drink = next((d for d in menu["drinks"] if d["index"] == choice["drink"]), None)
    if not chosen_set or not drink:
        return {"text": "položka už v menu není", "short": "položka už v menu není", "price": 0}
    size = drink["sizes"].get(choice["size"]) or {}
    temp = "teplé" if choice["temp"] == "hot" else "studené"
    size_name = "velké" if choice["size"] == "large" else "malé"
    return {
        "set": chosen_set["label"],
        "drink": f"{drink['label']}, {temp}, {size_name}",
        "extras": extras_text,
        "text": f"{chosen_set['label']} + {drink['label']}, {temp}, {size_name}"
                + (f" + {extras_text}" if extras_text else ""),
        "short": f"{chosen_set['label']} + {drink['label']}"
                 + (" + " + ", ".join(e["label"] for e in extras) if extras else ""),
        "price": chosen_set["price"] + drink["extra"] + (size.get("price") or 0) + sum(e["price"] for e in extras),
    }


def describe_extra(menu: dict, entry: dict) -> dict:
    """{"label", "text", "price"} of one extra, all its pieces together: "2× Míchaná vejce (kečup)"; options left at their default
    are not named, and a yes/no option only when it is yes."""
    extra = next((e for e in menu.get("extras", []) if e["index"] == entry["index"]), None)
    if not extra:
        return {"label": "položka už v menu není", "text": "položka už v menu není", "price": 0}
    price, words = extra["price"], []
    for option in extra["options"]:
        picked = (entry.get("options") or {}).get(str(option["index"]), option["default"])
        item = next((i for i in option["items"] if i["index"] == picked), None)
        if not item:
            continue
        price += item["price"]
        if (picked != option["default"] or option.get("always_named")) and item["text"]:
            words.append(item["text"])
    quantity = extra_quantity(entry)
    label = (f"{quantity}× " if quantity > 1 else "") + extra["label"]
    return {"label": label, "text": label + (f" ({', '.join(words)})" if words else ""), "price": price * quantity}
