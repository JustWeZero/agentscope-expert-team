"""Watch native EventSource traffic from the production web app without replacing the server."""

from playwright.sync_api import expect


WATCH = """() => {
    window.streams = []
    window.frames = []
    window.resets = []
    window.EventSource = class extends EventSource {
        constructor(...args) {
            super(...args)
            streams.push(this)
            this.addEventListener('task', e => frames.push(JSON.parse(e.data)))
            this.addEventListener('reset', e => resets.push(JSON.parse(e.data).code))
        }
    }
}"""


def observe(page):
    page.evaluate(WATCH)
    page.set_default_timeout(16000)


def connected(page, path):
    page.wait_for_function("""prefix => streams.at(-1)?.readyState === EventSource.OPEN &&
        streams.at(-1).url.includes(prefix + '/stream?after=') &&
        streams.filter(s => s.readyState !== EventSource.CLOSED).length === 1""", arg=path)


def cut(page):
    cursor = page.get_by_test_id("dialogue").get_attribute("data-cursor")
    page.context.set_offline(True)
    page.evaluate("""() => {
        const s = streams.at(-1)
        if (s.readyState !== EventSource.CLOSED) {
            s.close()
            s.dispatchEvent(new Event("error"))
        }
    }""")
    return cursor


def restored(page, cursor):
    page.context.set_offline(False)
    page.wait_for_function("""after => streams.slice(1).some(s => s.url.endsWith('?after=' + after))
        && streams.length > 1 && streams.at(-1).readyState === EventSource.OPEN""", arg=cursor)


def compare(page, snapshot):
    expected = [item["event_id"] for item in snapshot["activity"]]
    rows = page.locator("article > .trace li")
    expect(rows).to_have_count(len(expected))
    expect(page.get_by_test_id("dialogue")).to_have_attribute("data-cursor", snapshot["cursor"])
    actual = rows.evaluate_all("items => items.map(item => item.dataset.event)")
    assert actual == expected and len(set(actual)) == len(actual), (actual, expected)
    return actual


def streams(page):
    return page.evaluate("streams.map(s => new URL(s.url).pathname + new URL(s.url).search)")


def stopped(page):
    page.wait_for_function("streams.every(s => s.readyState === EventSource.CLOSED)")
