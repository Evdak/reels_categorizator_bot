// Чистые функции разметки — без состояния и без fetch, только DOM/строки.
// Используются из app.js.
window.Render = (function () {
  function escapeHtml(text) {
    var div = document.createElement("div");
    div.textContent = text == null ? "" : String(text);
    return div.innerHTML;
  }

  function categoryChips(categories, active, onPick) {
    var wrap = document.getElementById("category-chips");
    wrap.innerHTML = "";

    var all = document.createElement("button");
    all.type = "button";
    all.className = "btn btn-sm btn-outline-secondary chip" + (active ? "" : " active");
    all.textContent = "Все";
    all.addEventListener("click", function () { onPick(null); });
    wrap.appendChild(all);

    categories.forEach(function (item) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-sm btn-outline-secondary chip" +
        (active === item.category ? " active" : "");
      btn.textContent = item.category + " (" + item.n + ")";
      btn.addEventListener("click", function () { onPick(item.category); });
      wrap.appendChild(btn);
    });
  }

  function videoCard(video, onOpen) {
    var col = document.createElement("div");
    col.className = "col";

    var card = document.createElement("div");
    card.className = "card video-card h-100 position-relative";
    card.addEventListener("click", function () { onOpen(video.id); });

    var img = document.createElement("img");
    img.className = "video-thumb card-img-top";
    img.loading = "lazy";
    img.src = video.thumb_url || "";
    img.alt = "";
    card.appendChild(img);

    if (video.status === "partial") {
      var badge = document.createElement("span");
      badge.className = "badge text-bg-warning partial-badge";
      badge.textContent = "не разобрано";
      card.appendChild(badge);
    }

    var body = document.createElement("div");
    body.className = "card-body";
    var title = document.createElement("div");
    title.className = "card-title";
    title.textContent = video.title || "Без описания";
    body.appendChild(title);

    if (video.category) {
      var cat = document.createElement("div");
      cat.className = "text-body-secondary small";
      cat.textContent = video.category;
      body.appendChild(cat);
    }

    card.appendChild(body);
    col.appendChild(card);
    return col;
  }

  function searchHitCard(hit, onOpen) {
    var col = document.createElement("div");
    col.className = "col-12";

    var card = document.createElement("div");
    card.className = "card mb-2";
    card.addEventListener("click", function () { onOpen(hit.id); });
    card.style.cursor = "pointer";

    var body = document.createElement("div");
    body.className = "card-body py-2";
    var title = document.createElement("div");
    title.className = "fw-semibold";
    title.textContent = hit.title;
    body.appendChild(title);

    if (hit.reason) {
      var reason = document.createElement("div");
      reason.className = "text-body-secondary small";
      reason.textContent = hit.reason;
      body.appendChild(reason);
    } else if (hit.category) {
      var cat = document.createElement("div");
      cat.className = "text-body-secondary small";
      cat.textContent = hit.category;
      body.appendChild(cat);
    }

    card.appendChild(body);
    col.appendChild(card);
    return col;
  }

  function videoModalContent(video, handlers) {
    var tags = (video.tags || [])
      .map(function (t) { return '<span class="badge text-bg-secondary me-1">' +
        escapeHtml(t) + "</span>"; })
      .join("");

    return (
      '<div class="modal-header">' +
        '<h5 class="modal-title">' + escapeHtml(video.title || "Без описания") + "</h5>" +
        '<button type="button" class="btn-close" data-bs-dismiss="modal"></button>' +
      "</div>" +
      '<div class="modal-body">' +
        (video.thumb_url
          ? '<img src="' + escapeHtml(video.thumb_url) +
            '" class="img-fluid rounded mb-2" alt="">'
          : "") +
        (video.status === "partial"
          ? '<div class="alert alert-warning py-1">Разбор не завершён — ' +
            "название и тема могут отсутствовать.</div>"
          : "") +
        (video.summary
          ? '<p>' + escapeHtml(video.summary) + "</p>"
          : "") +
        (video.category
          ? '<p class="text-body-secondary small mb-1">Тема: ' +
            escapeHtml(video.category) + "</p>"
          : "") +
        (tags ? '<div class="mb-2">' + tags + "</div>" : "") +
        '<div class="mb-2">' +
          '<label class="form-label small text-body-secondary">Личная пометка</label>' +
          '<textarea class="form-control" id="note-input" rows="2">' +
          escapeHtml(video.user_note || "") + "</textarea>" +
        "</div>" +
        '<a href="' + escapeHtml(video.url) +
          '" target="_blank" rel="noopener" class="d-block small mb-2">Открыть в ' +
          escapeHtml(video.platform) + "</a>" +
      "</div>" +
      '<div class="modal-footer">' +
        '<button type="button" class="btn btn-outline-danger me-auto" id="btn-delete">' +
          "Удалить" +
        "</button>" +
        '<button type="button" class="btn btn-primary" id="btn-save-note">' +
          "Сохранить пометку" +
        "</button>" +
      "</div>"
    );
  }

  return {
    categoryChips: categoryChips,
    videoCard: videoCard,
    searchHitCard: searchHitCard,
    videoModalContent: videoModalContent,
  };
})();
