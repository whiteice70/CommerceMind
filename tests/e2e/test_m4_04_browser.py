from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, sync_playwright

BASE_URL = "http://127.0.0.1:8080"
BACKEND_URL = "http://127.0.0.1:8000"
MULTI_EMAIL = "multi@example.test"
MULTI_PASSWORD = "Multi-Store-2026"
SMOKE_PASSWORD = "Smoke-Local-Demo-2026"


def _chromium_executable() -> str | None:
    override = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
    if override and Path(override).exists():
        return override
    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    root = local / "ms-playwright"
    if not root.exists():
        return None
    candidates: list[Path] = []
    for pattern in (
        "chromium-*/chrome-win64/chrome.exe",
        "chromium-*/chrome-win/chrome.exe",
        "chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe",
    ):
        candidates.extend(sorted(root.glob(pattern), reverse=True))
    return str(candidates[0]) if candidates else None


@pytest.fixture
def browser():
    # Earlier integration tests may leave WindowsSelectorEventLoopPolicy active;
    # Playwright's sync driver needs a subprocess-capable Proactor loop on Windows.
    previous_policy = None
    if sys.platform == "win32":
        previous_policy = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=_chromium_executable(),
                headless=True,
                args=["--disable-dev-shm-usage"],
            )
            try:
                yield browser
            finally:
                browser.close()
    finally:
        if previous_policy is not None:
            asyncio.set_event_loop_policy(previous_policy)


def login(page: Page, store_slug: str = "shop-a") -> None:
    page.goto(f"{BASE_URL}/", wait_until="domcontentloaded")
    page.get_by_test_id("login-email").fill(MULTI_EMAIL)
    page.get_by_test_id("login-password").fill(MULTI_PASSWORD)
    page.get_by_test_id("login-submit").click()
    option = page.get_by_test_id(f"store-option-{store_slug}")
    option.wait_for(state="visible", timeout=15000)
    option.click()
    page.get_by_test_id("auth-session").wait_for(state="visible", timeout=15000)
    page.get_by_test_id("chat-panel").wait_for(state="visible", timeout=15000)


def send_message(page: Page, text: str, expected_assistant_count: int) -> None:
    page.wait_for_function(
        "() => { const el = document.querySelector('[data-testid=\"chat-input\"]'); return el && !el.disabled; }",
        timeout=20000,
    )
    page.get_by_test_id("chat-input").fill(text)
    page.get_by_test_id("chat-send").click()
    page.wait_for_function(
        "(count) => document.querySelectorAll('[data-testid=\"message\"][data-role=\"assistant\"]').length === count && (() => { const el = document.querySelector('[data-testid=\"chat-input\"]'); return el && !el.disabled; })()",
        arg=expected_assistant_count,
        timeout=25000,
    )



def cards(page: Page) -> list[dict]:
    return page.evaluate(
        """() => [...document.querySelectorAll('[data-testid="product-card"]')].map((card) => ({
            batchId: card.dataset.batchId,
            messageSeq: card.dataset.messageSeq,
            items: [...card.querySelectorAll('[data-testid="product-item"]')].map((row) => ({
                sku: row.dataset.sku,
                position: Number(row.dataset.position),
                priceMinor: Number(row.dataset.priceMinor),
                currency: row.dataset.currency,
                text: row.textContent,
                priceText: row.querySelector('[data-testid="product-price"]')?.textContent ?? '',
            })),
        }))"""
    )


def assistant_texts(page: Page) -> list[str]:
    return page.evaluate(
        """() => [...document.querySelectorAll('[data-testid="message"][data-role="assistant"] .chat-message__content')].map((el) => el.textContent ?? '')"""
    )


def wait_cards(page: Page, count: int) -> None:
    page.wait_for_function(
        "(count) => document.querySelectorAll('[data-testid=\"product-card\"]').length === count",
        arg=count,
        timeout=20000,
    )


def parse_sse_batch_ids(body: str) -> list[str]:
    batches: list[str] = []
    for block in body.split("\n\n"):
        if "event: products" not in block:
            continue
        for line in block.splitlines():
            if line.startswith("data:"):
                data = json.loads(line.split(":", 1)[1].strip())
                if "batch_id" in data:
                    batches.append(data["batch_id"])
    return batches


def create_batch_via_api(email: str, password: str, tenant_slug: str) -> str:
    with httpx.Client(base_url=BACKEND_URL, timeout=20, trust_env=False) as client:
        login_response = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
        )
        assert login_response.status_code == 200, login_response.text
        login_body = login_response.json()
        tenant_id = next(
            store["tenant_id"]
            for store in login_body.get("stores", [login_body.get("active_tenant")])
            if store["slug"] == tenant_slug
        )
        selected = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password, "tenant_id": tenant_id},
            headers={"Origin": BASE_URL},
        )
        assert selected.status_code == 200, selected.text
        token = selected.json()["access_token"]
        created = client.post(
            "/api/v1/conversations",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert created.status_code == 201, created.text
        conversation_id = created.json()["conversation_id"]
        response = client.post(
            "/api/v1/chat/stream",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "conversation_id": conversation_id,
                "client_message_id": f"api-{int(time.time() * 1000)}",
                "text": "6000 以内，写 Python",
            },
        )
        assert response.status_code == 200, response.text
        batch_ids = parse_sse_batch_ids(response.text)
        assert batch_ids, response.text
        return batch_ids[-1]


def test_browser_steps_1_to_3_refresh_history_and_store_switch(live_stack, browser):
    context = browser.new_context(viewport={"width": 1280, "height": 1000})
    page = context.new_page()
    login(page, "shop-a")

    send_message(page, "6000 以内，写 Python", 1)
    wait_cards(page, 1)
    first_cards = cards(page)
    assert len(first_cards) == 1
    first_batch = first_cards[0]["batchId"]
    assert [item["sku"] for item in first_cards[0]["items"]] == ["P01", "P02"]
    assert [item["priceMinor"] for item in first_cards[0]["items"]] == [549900, 579900]
    assert first_cards[0]["items"][0]["priceText"] == "¥5,499.00"
    assert first_cards[0]["items"][1]["priceText"] == "¥5,799.00"
    assert "历史快照" in page.get_by_test_id("historical-price-tag").first.inner_text()

    # Step 2: "第二款是什么" uses this tab's latest rendered batch.
    send_message(page, "第二款是什么", 2)
    wait_cards(page, 2)
    second_cards = cards(page)
    assert second_cards[1]["batchId"] != first_batch
    assert [item["sku"] for item in second_cards[1]["items"]] == ["P02"]
    assert second_cards[1]["items"][0]["priceMinor"] == 579900
    conversation_id = page.get_by_test_id("conversation-id").inner_text().strip()
    assert conversation_id

    # Step 3: restart API, refresh browser, history/conditions must survive.
    live_stack.restart_backend()
    page.reload(wait_until="domcontentloaded")
    page.get_by_test_id("auth-session").wait_for(state="visible", timeout=20000)
    page.wait_for_function(
        "() => document.querySelectorAll('[data-testid=\"message\"]').length === 4 && document.querySelectorAll('[data-testid=\"product-card\"]').length === 2",
        timeout=25000,
    )
    reloaded_cards = cards(page)
    assert reloaded_cards[0]["batchId"] == first_batch
    assert [item["priceMinor"] for item in reloaded_cards[0]["items"]] == [549900, 579900]
    assert [item["sku"] for item in reloaded_cards[1]["items"]] == ["P02"]
    assert page.get_by_test_id("conversation-id").inner_text().strip() == conversation_id

    send_message(page, "内存至少 32GB", 3)
    wait_cards(page, 3)
    third_cards = cards(page)
    assert [item["sku"] for item in third_cards[2]["items"]] == ["P02"]
    assert third_cards[2]["items"][0]["priceMinor"] == 579900
    third_text = assistant_texts(page)[2]
    assert "32GB" in third_text and "预算≤6000.00元" in third_text and "用途=programming" in third_text
    # Earlier cards remain historical snapshots after the new turn.
    assert [item["priceMinor"] for item in cards(page)[0]["items"]] == [549900, 579900]

    # Store switch clears private chat state, URL and batch references.
    page.get_by_test_id("switch-shop-b").click()
    page.wait_for_function(
        "() => document.querySelector('[data-testid=\"chat-context\"]')?.textContent?.includes('乙店') ?? false",
        timeout=20000,
    )
    page.wait_for_function(
        "() => document.querySelectorAll('[data-testid=\"message\"]').length === 0 && document.querySelectorAll('[data-testid=\"product-card\"]').length === 0",
        timeout=15000,
    )
    assert "conversation=" not in page.url
    send_message(page, "6000 以内，写 Python", 1)
    wait_cards(page, 1)
    b_cards = cards(page)
    assert [item["sku"] for item in b_cards[0]["items"]] == ["P01"]
    assert b_cards[0]["items"][0]["priceMinor"] == 399900
    assert "乙店" in assistant_texts(page)[0]

    # Replaying the old store-A conversation in store B is indistinguishable from missing.
    page.goto(f"{BASE_URL}/?conversation={conversation_id}", wait_until="domcontentloaded")
    page.get_by_test_id("chat-error").wait_for(state="visible", timeout=20000)
    assert "CONVERSATION_NOT_FOUND" in page.get_by_test_id("chat-error").inner_text()
    assert page.locator('[data-testid="product-card"]').count() == 0
    assert page.locator('[data-testid="message"]').count() == 0
    context.close()


def test_browser_half_products_packet_recovers_full_snapshot_once_and_rejects_overflow(live_stack, browser):
    context = browser.new_context(viewport={"width": 1280, "height": 1000})
    page = context.new_page()
    requests: list[tuple[str, str, str | None]] = []
    page.on(
        "request",
        lambda request: requests.append((request.method, request.url, request.post_data))
        if "/api/v1/" in request.url
        else None,
    )
    login(page, "shop-a")
    send_message(page, "6000 以内，写 Python", 1)
    wait_cards(page, 1)
    first_batch = cards(page)[0]["batchId"]

    intercepted = {"done": False}

    def truncate_second_stream(route, request):
        if (
            not intercepted["done"]
            and request.method == "POST"
            and "/api/v1/chat/stream" in request.url
        ):
            body = json.loads(request.post_data or "{}")
            if body.get("text") == "第二款是什么":
                intercepted["done"] = True
                full = route.fetch()
                text = full.text()
                marker = "event: products"
                index = text.find(marker)
                assert index >= 0, text
                cut = index + len(marker) + len("\ndata: ") + 36
                truncated = text[:cut]
                assert "done" not in truncated.split("event: products", 1)[0]
                route.fulfill(
                    status=full.status,
                    headers={"content-type": "text/event-stream; charset=utf-8"},
                    body=truncated,
                )
                return
        route.continue_()

    page.route("**/api/v1/chat/stream", truncate_second_stream)
    page.evaluate(
        """() => {
            window.__cardSnapshots = [];
            const root = document.querySelector('[data-testid="chat-messages"]');
            const record = () => {
                window.__cardSnapshots.push([...root.querySelectorAll('[data-testid="product-card"]')].map((card) => ({
                    batchId: card.dataset.batchId,
                    skus: [...card.querySelectorAll('[data-testid="product-item"]')].map((item) => item.dataset.sku),
                })));
            };
            const observer = new MutationObserver(record);
            observer.observe(root, { childList: true, subtree: true, characterData: true });
            window.__cardObserver = observer;
        }"""
    )

    send_message(page, "第二款是什么", 2)
    wait_cards(page, 2)
    page.wait_for_function("() => window.__cardSnapshots.length > 0", timeout=5000)
    snapshots = page.evaluate("() => window.__cardSnapshots")
    for snapshot in snapshots:
        assert len(snapshot) <= 2
        batch_ids = [card["batchId"] for card in snapshot]
        assert len(batch_ids) == len(set(batch_ids))
        for card in snapshot:
            assert len(card["skus"]) >= 1  # no half-rendered card ever appears

    recovered_cards = cards(page)
    assert len(recovered_cards) == 2
    assert recovered_cards[0]["batchId"] == first_batch
    assert recovered_cards[1]["batchId"] != first_batch
    assert [item["sku"] for item in recovered_cards[1]["items"]] == ["P02"]
    assert recovered_cards[1]["items"][0]["priceMinor"] == 579900
    assert "甲店 P02 32GB 编程本" in recovered_cards[1]["items"][0]["text"]
    assert page.locator('[data-testid="message"]').count() == 4
    assert page.locator('[data-testid="resume-turn"]').count() == 0

    # Recovery used GET /runs and history, not a second chat POST for the same text.
    posts = [
        json.loads(body or "{}")
        for method, url, body in requests
        if method == "POST" and "/api/v1/chat/stream" in url
    ]
    assert [post["text"] for post in posts].count("第二款是什么") == 1
    assert any(
        method == "GET" and "/api/v1/runs/" in url for method, url, _ in requests
    )

    # Out-of-range ordinal in a single-item batch is refused, not silently clamped.
    send_message(page, "第9款是什么", 3)
    wait_cards(page, 2)
    assert page.locator('[data-testid="message"]').count() == 6
    last_text = assistant_texts(page)[-1]
    assert "第 9 款" in last_text and "没有" in last_text
    context.close()


def test_browser_lost_response_resends_same_message_id_after_refresh(live_stack, browser):
    context = browser.new_context(viewport={"width": 1280, "height": 1000})
    page = context.new_page()
    chat_posts: list[dict] = []
    page.on(
        "request",
        lambda request: chat_posts.append(json.loads(request.post_data or "{}"))
        if request.method == "POST" and "/api/v1/chat/stream" in request.url
        else None,
    )
    login(page, "shop-a")

    dropped = {"done": False}

    def drop_first_response(route, request):
        if not dropped["done"] and request.method == "POST":
            dropped["done"] = True
            # The server processes and commits the turn, but the browser never
            # receives headers/body: it must retry with the same message id.
            route.fetch()
            route.abort()
            return
        route.continue_()

    page.route("**/api/v1/chat/stream", drop_first_response)
    page.get_by_test_id("chat-input").fill("6000 以内，写 Python")
    page.get_by_test_id("chat-send").click()
    page.get_by_test_id("resume-turn").wait_for(state="visible", timeout=20000)
    page.get_by_test_id("pending-user-message").wait_for(state="visible", timeout=5000)
    assert page.locator('[data-testid="message"]').count() == 0
    assert page.locator('[data-testid="product-card"]').count() == 0
    pending = page.evaluate("() => JSON.parse(sessionStorage.getItem('cm.pending_turn.v1'))")
    assert pending is not None and pending["runId"] is None
    original_message_id = pending["clientMessageId"]
    assert original_message_id

    # Server already committed one completed run despite the lost response.
    counts_after_loss = live_stack.counts()
    assert counts_after_loss == {
        "runs": 1,
        "messages": 2,
        "batches": 1,
        "conversations": 1,
    }

    # Refresh loses in-memory state; ChatPanel restores the pending turn and
    # resends the SAME client_message_id, which returns the completed snapshot.
    page.reload(wait_until="domcontentloaded")
    page.get_by_test_id("auth-session").wait_for(state="visible", timeout=20000)
    page.wait_for_function(
        "() => sessionStorage.getItem('cm.pending_turn.v1') === null && document.querySelectorAll('[data-testid=\"message\"]').length === 2 && document.querySelectorAll('[data-testid=\"product-card\"]').length === 1",
        timeout=25000,
    )
    assert page.locator('[data-testid="resume-turn"]').count() == 0
    assert page.locator('[data-testid="pending-user-message"]').count() == 0
    restored_cards = cards(page)
    assert len(restored_cards) == 1
    assert [item["sku"] for item in restored_cards[0]["items"]] == ["P01", "P02"]
    assert [item["priceMinor"] for item in restored_cards[0]["items"]] == [549900, 579900]
    assert page.locator('[data-testid="message"]').count() == 2
    assert live_stack.counts() == counts_after_loss

    matching = [post for post in chat_posts if post.get("text") == "6000 以内，写 Python"]
    assert len(matching) == 2
    assert matching[0]["client_message_id"] == original_message_id
    assert matching[1]["client_message_id"] == original_message_id
    assert all("thread_id" not in post and "tenant_id" not in post for post in matching)
    context.close()


def test_browser_two_tabs_use_own_batches_and_foreign_batch_is_invisible(live_stack, browser):
    context = browser.new_context(viewport={"width": 1280, "height": 1000})
    page1 = context.new_page()
    login(page1, "shop-a")
    send_message(page1, "6000 以内，写 Python", 1)
    wait_cards(page1, 1)
    first_cards = cards(page1)
    first_batch = first_cards[0]["batchId"]
    assert [item["sku"] for item in first_cards[0]["items"]] == ["P01", "P02"]
    conversation_id = page1.get_by_test_id("conversation-id").inner_text().strip()

    # Same conversation in a second tab; cookies are shared, tab state is not.
    page2 = context.new_page()
    page2.goto(f"{BASE_URL}/?conversation={conversation_id}", wait_until="domcontentloaded")
    page2.get_by_test_id("auth-session").wait_for(state="visible", timeout=20000)
    page2.wait_for_function(
        "() => document.querySelectorAll('[data-testid=\"message\"]').length === 2 && document.querySelectorAll('[data-testid=\"product-card\"]').length === 1",
        timeout=25000,
    )
    assert cards(page2)[0]["batchId"] == first_batch

    # Change P01 price so a new batch in the same conversation has reversed order.
    live_stack.set_product_price("shop-a", "P01", 599900)
    send_message(page2, "6000 以内，写 Python", 2)
    wait_cards(page2, 2)
    page2_cards = cards(page2)
    second_batch = page2_cards[1]["batchId"]
    assert second_batch != first_batch
    assert [item["sku"] for item in page2_cards[1]["items"]] == ["P02", "P01"]
    assert [item["priceMinor"] for item in page2_cards[1]["items"]] == [579900, 599900]

    # Tab 2 asks "第二款" from its latest batch [P02, P01] -> P01 @ 5999.
    send_message(page2, "第二款是什么", 3)
    wait_cards(page2, 3)
    tab2_last = cards(page2)[-1]
    assert [item["sku"] for item in tab2_last["items"]] == ["P01"]
    assert tab2_last["items"][0]["priceMinor"] == 599900

    # Tab 1 never loaded the second batch; its latest is still [P01, P02] -> P02 @ 5799.
    assert page1.locator('[data-testid="message"]').count() == 2
    page1_posts: list[dict] = []
    page1.on(
        "request",
        lambda request: page1_posts.append(json.loads(request.post_data or "{}"))
        if request.method == "POST" and "/api/v1/chat/stream" in request.url
        else None,
    )
    send_message(page1, "第二款是什么", 4)
    wait_cards(page1, 4)
    assert page1_posts[-1]["text"] == "第二款是什么"
    assert page1_posts[-1]["reference_batch_id"] == first_batch
    tab1_last = cards(page1)[-1]
    assert [item["sku"] for item in tab1_last["items"]] == ["P02"]
    assert tab1_last["items"][0]["priceMinor"] == 579900
    assert page1.locator('[data-testid="message"]').count() == 8

    # A batch from store B is passed to a store-A tab: it must be invisible.
    foreign_batch = create_batch_via_api(
        "buyer-b@example.test", SMOKE_PASSWORD, "shop-b"
    )
    assert foreign_batch != first_batch
    page1_cards_before = len(cards(page1))

    def inject_foreign_batch(route, request):
        if request.method == "POST" and "/api/v1/chat/stream" in request.url:
            body = json.loads(request.post_data or "{}")
            if body.get("text") == "第二款是什么":
                body["reference_batch_id"] = foreign_batch
                route.continue_(post_data=json.dumps(body))
                return
        route.continue_()

    page1.route("**/api/v1/chat/stream", inject_foreign_batch)
    send_message(page1, "第二款是什么", 5)
    page1.wait_for_function(
        "(count) => document.querySelectorAll('[data-testid=\"product-card\"]').length === count",
        arg=page1_cards_before,
        timeout=15000,
    )
    foreign_reply = assistant_texts(page1)[-1]
    assert "不可用" in foreign_reply
    assert "3999" not in foreign_reply and "乙店" not in foreign_reply
    assert page1.locator('[data-testid="message"]').count() == 10

    # Asking "第二款" in a fresh conversation without any batch is clarified.
    page2.get_by_test_id("new-conversation").click()
    page2.wait_for_function(
        "() => document.querySelectorAll('[data-testid=\"message\"]').length === 0",
        timeout=10000,
    )
    send_message(page2, "第二款是什么", 1)
    wait_cards(page2, 0)
    fresh_reply = assistant_texts(page2)[-1]
    assert "批次" in fresh_reply and "重新描述" in fresh_reply
    context.close()
