// Host-owned code evaluated in an isolated Chromium world for one document.
const scan = (() => {
    const clip = (value, limit) => value.slice(0, limit).toWellFormed();
    const links = new Map(), lines = new Set();
    let content = '', first = true, replaced = false, hasPane = false;
    let textTruncated = false, linksTruncated = false, scrollTruncated = false;
    let discoveryBudget = 100000, anchorBudget = 5000;
    const stalled = new Set();
    let lastTarget = null, lastTop = 0;

    function sample() {
        // The document element's rendered innerText includes visible children
        // of display:contents and excludes display:none subtrees.
        const root = document.documentElement;
        const raw = getComputedStyle(root).display === 'none' ? '' : root.innerText || '';
        const current = clip(raw, 100000);
        textTruncated ||= current.length < raw.length;
        const currentLines = new Set(current.split('\n'));
        if (first) {
            content = current;
            for (const line of currentLines) lines.add(line);
        } else {
            for (const line of lines) {
                if (line && !currentLines.has(line)) { replaced = true; break; }
            }
            for (const line of currentLines) {
                if (!line || lines.has(line)) continue;
                const addition = (content ? '\n' : '') + line;
                if (addition.length > 100000 - content.length) {
                    textTruncated = true;
                    content += clip(addition, 100000 - content.length);
                    break;
                }
                lines.add(line);
                content += addition;
            }
        }
        first = false;

        const present = new Set();
        for (const a of document.links) {
            if (anchorBudget <= 0) { linksTruncated = true; break; }
            anchorBudget--;
            if (a.tagName !== 'A' || !['http:', 'https:'].includes(a.protocol)
                || !a.checkVisibility({visibilityProperty: true})) continue;
            if (a.href.length > 2048) { linksTruncated = true; continue; }
            if (links.has(a.href)) { present.add(a.href); continue; }
            if (links.size === 100) { linksTruncated = true; continue; }
            const label = a.innerText?.trim() || '';
            linksTruncated ||= label.length > 256;
            links.set(a.href, {href: a.href, text: clip(label, 256)});
            present.add(a.href);
        }
        if (present.size < links.size) replaced = true;
    }

    function next(readPanes, remaining) {
        sample();
        if (lastTarget && lastTarget.scrollTop <= lastTop) {
            stalled.add(lastTarget);
            scrollTruncated = true;
        }
        const root = document.scrollingElement;
        const movable = el => el && !stalled.has(el)
            && el.scrollHeight - el.clientHeight - el.scrollTop > 1;
        let target = movable(root) ? root : null;
        const elements = document.getElementsByTagName('*');
        const limit = Math.min(elements.length, 5000, discoveryBudget);
        discoveryBudget -= limit;
        for (let i = 0; i < limit; i++) {
            const el = elements[i];
            if (el === root || el.clientHeight < 1 || el.scrollHeight <= el.clientHeight + 1) continue;
            if (!['auto', 'scroll', 'overlay'].includes(getComputedStyle(el).overflowY)
                || !el.checkVisibility({visibilityProperty: true})) continue;
            hasPane = true;
            if (readPanes && !target && movable(el)) target = el;
        }
        if (limit < elements.length) scrollTruncated = true;
        if (!target) return 0;
        const distance = Math.min(target.clientHeight, 760, remaining,
                                  target.scrollHeight - target.clientHeight - target.scrollTop);
        if (distance <= 0) { scrollTruncated = true; return 0; }
        lastTarget = target;
        lastTop = target.scrollTop;
        target.scrollTo({top: lastTop + distance, behavior: 'instant'});
        return distance;
    }

    function result() {
        return {
            content, links: [...links.values()], title: clip(document.title, 512),
            url: clip(location.href, 4096), content_type: document.contentType.slice(0, 128),
            text_truncated: textTruncated, links_truncated: linksTruncated,
            scroll_truncated: scrollTruncated || replaced,
            truncated: location.href.length > 4096 || document.title.length > 512,
        };
    }
    return {next, sample, result, imagePartial: () => hasPane || replaced || scrollTruncated};
})();
