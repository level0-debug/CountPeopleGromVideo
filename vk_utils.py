import json

def make_vk_inline_keyboard(buttons_rows):
    """
    Формирует корректную JSON-строку клавиатуры для VK API.
    buttons_rows: list[list[dict]]
    Пример: [[{'label': '🔄 Обновить', 'cmd': 'refresh', 'color': 'primary'}]]
    """
    kb_structure = {"inline": True, "buttons": []}
    for row in buttons_rows:
        kb_row = []
        for btn in row:
            # 🔥 VK требует payload СТРОГО в виде JSON-строки
            payload = json.dumps({"cmd": btn.get("cmd", "")})
            kb_row.append({
                "action": {
                    "type": "callback",
                    "label": btn.get("label", "Button"),
                    "payload": payload
                },
                "color": btn.get("color", "primary")  # primary, positive, negative, default
            })
        kb_structure["buttons"].append(kb_row)

    # 🔥 Возвращаем готовую JSON-строку (VK принимает только string)
    return json.dumps(kb_structure)