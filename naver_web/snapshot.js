// Only rendered search controls and links. No private endpoints or page state.
() => {
  const all = (node, css) => [...node.querySelectorAll(css)];
  const visible = n => n.getBoundingClientRect().height > 0 &&
                       getComputedStyle(n).visibility !== 'hidden';
  const text = n => (n?.innerText || '').replace(/새 창 열림/g, '').trim();
  const content = document.body?.innerText || '';
  const lists = all(document, '.fds-news-item-list-tab');
  const cards = [];
  let malformed = false;
  for (const list of lists) {
    for (const node of list.children) {
      if (node.tagName === 'HR' || node.getAttribute('role') === 'separator') continue;
      const links = key => all(node, 'a[data-heatmap-target=".' + key + '"]');
      const titles = links('tit');
      if (!titles.length && !text(node) && !node.querySelector('a')) continue;
      const title = titles[0];
      const nav = links('nav')[0];
      const publisher = links('prof').map(text).find(Boolean);
      if (titles.length !== 1 || !text(title) || !title.getAttribute('href') || !publisher ||
          (nav && !nav.getAttribute('href'))) {
        malformed = true;
        continue;
      }
      cards.push({title: text(title), publisher, original_url: title.href,
                  naver_url: nav?.href || ''});
    }
  }
  const loaders = all(document, '._infinite_loading');
  const textBeforeResults = content.split(lists[0]?.innerText?.slice(0, 65) || '\0')[0];
  return {
    header: textBeforeResults.slice(0, 1800),
    selections: all(document, '[aria-selected=true]').filter(visible).map(text),
    restricted: /자동입력 방지|비정상적인 접근|서비스 이용이 제한|접근이 제한|자동화된 요청|로봇이 아닙니다|unusual traffic|access denied/i.test(textBeforeResults)
      || all(document, 'iframe[src*="captcha"], input[name="captcha"]').some(visible),
    error: /일시적인 오류|결과를 불러오지 못|서비스 접속이 원활하지/.test(content),
    malformed: malformed || cards.length !== all(document, '.fds-news-item-list-tab a[data-heatmap-target=".tit"]').length,
    hasLoader: !!loaders.length,
    busy: loaders.some(visible) || all(document, '.fds-news-tab [aria-busy=true], .fds-news-tab [role=progressbar]').some(visible),
    bottom: window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 3,
    footer: content.includes('뉴스 기사와 댓글'),
    cards
  };
}
