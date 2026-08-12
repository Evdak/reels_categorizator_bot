(function () {
  var tg = window.Telegram && window.Telegram.WebApp;
  if (tg) {
    tg.ready();
    tg.expand();
    tg.onEvent("themeChanged", function () {
      document.documentElement.setAttribute("data-bs-theme", tg.colorScheme);
    });
  }

  var state = {
    category: null,
    offset: 0,
    limit: 30,
    mode: "catalog", // catalog | search
    videos: [],
  };

  var grid = document.getElementById("video-grid");
  var statusLine = document.getElementById("status-line");
  var loadMoreBtn = document.getElementById("btn-load-more");
  var searchInput = document.getElementById("search-input");
  var videoModalEl = document.getElementById("video-modal");
  var videoModal = new bootstrap.Modal(videoModalEl);
  var videoModalContent = document.getElementById("video-modal-content");

  function authHeader() {
    var initData = tg && tg.initData;
    return initData ? { Authorization: "tma " + initData } : {};
  }

  function api(path) {
    return fetch(path, { headers: authHeader() }).then(function (res) {
      if (!res.ok) {
        throw new Error("HTTP " + res.status);
      }
      return res.json();
    });
  }

  function setStatus(text) {
    statusLine.textContent = text || "";
  }

  function loadCategories() {
    api("/api/categories/").then(function (data) {
      Render.categoryChips(data.categories, state.category, function (category) {
        state.category = category;
        resetAndLoad();
      });
    });
  }

  function resetAndLoad() {
    state.mode = "catalog";
    state.offset = 0;
    state.videos = [];
    grid.innerHTML = "";
    loadCatalogPage();
  }

  function loadCatalogPage() {
    var params = new URLSearchParams();
    params.set("limit", state.limit);
    params.set("offset", state.offset);
    if (state.category) params.set("category", state.category);

    setStatus("Загрузка…");
    api("/api/videos/?" + params.toString())
      .then(function (data) {
        setStatus("");
        data.videos.forEach(function (video) {
          grid.appendChild(Render.videoCard(video, openVideo));
        });
        state.offset += data.videos.length;
        loadMoreBtn.classList.toggle("d-none", data.videos.length < state.limit);
      })
      .catch(function () { setStatus("Не удалось загрузить каталог."); });
  }

  function runSearch(mode) {
    var q = searchInput.value.trim();
    if (!q) return;
    state.mode = "search";
    grid.innerHTML = "";
    loadMoreBtn.classList.add("d-none");
    setStatus(mode === "ai" ? "Ищу с помощью ИИ…" : "Ищу…");

    var url = mode === "ai"
      ? "/api/search/ai/?q=" + encodeURIComponent(q)
      : "/api/search/plain/?q=" + encodeURIComponent(q) +
        (state.category ? "&category=" + encodeURIComponent(state.category) : "");

    api(url)
      .then(function (data) {
        grid.innerHTML = "";
        if (!data.results.length) {
          setStatus("Ничего не нашлось.");
          return;
        }
        var note = data.degraded && data.degraded.length
          ? " (без ИИ-разбора — модель недоступна)"
          : "";
        setStatus("Найдено: " + data.results.length + note);
        data.results.forEach(function (hit) {
          grid.appendChild(Render.searchHitCard(hit, openVideo));
        });
      })
      .catch(function () { setStatus("Поиск сейчас недоступен."); });
  }

  function openVideo(id) {
    api("/api/videos/" + id + "/").then(function (video) {
      videoModalContent.innerHTML = Render.videoModalContent(video);
      videoModal.show();

      document.getElementById("btn-save-note").addEventListener("click", function () {
        var note = document.getElementById("note-input").value.trim();
        if (!note) return;
        fetch("/api/videos/" + id + "/note/", {
          method: "PATCH",
          headers: Object.assign({ "Content-Type": "application/json" }, authHeader()),
          body: JSON.stringify({ note: note }),
        }).then(function (res) {
          if (res.ok) setStatus("Пометка сохранена.");
        });
      });

      document.getElementById("btn-delete").addEventListener("click", function () {
        if (!window.confirm("Удалить это видео из каталога?")) return;
        fetch("/api/videos/" + id + "/", { method: "DELETE", headers: authHeader() }).then(
          function (res) {
            if (res.ok) {
              videoModal.hide();
              resetAndLoad();
            }
          }
        );
      });
    });
  }

  document.getElementById("btn-search-plain").addEventListener("click", function () {
    runSearch("plain");
  });
  document.getElementById("btn-search-ai").addEventListener("click", function () {
    runSearch("ai");
  });
  searchInput.addEventListener("keydown", function (event) {
    if (event.key === "Enter") runSearch("plain");
  });
  loadMoreBtn.addEventListener("click", function () {
    if (state.mode === "catalog") loadCatalogPage();
  });

  loadCategories();
  resetAndLoad();
})();
