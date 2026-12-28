(() => {
  const modal = document.getElementById("wbNumberCamera");
  if (!modal) return;
  const video = modal.querySelector("video");
  const status = modal.querySelector("[data-wb-camera-status]");
  const form = modal.querySelector("form");
  const input = form.elements.barcode;
  const canvas = document.createElement("canvas");
  let session;

  function stop() {
    session?.abort();
    session = null;
    video.srcObject?.getTracks().forEach((track) => track.stop());
    video.srcObject = null;
  }

  function frame() {
    // Эта область совпадает с рамкой поверх видео в шаблоне.
    const width = video.videoWidth * 0.72;
    const height = video.videoHeight * 0.40;
    const scale = Math.min(1, 1000 / width, 500 / height);
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    canvas.getContext("2d").drawImage(
      video, video.videoWidth * 0.14, video.videoHeight * 0.30,
      width, height, 0, 0, canvas.width, canvas.height
    );
    return new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.85));
  }

  async function read(signal) {
    let previous = "";
    for (let attempt = 0; attempt < 12 && !signal.aborted; attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, 900));
      if (signal.aborted || video.readyState < 2) continue;
      const jpeg = await frame();
      if (!jpeg || signal.aborted) return;
      const response = await fetch(modal.dataset.readUrl, {
        method: "POST",
        headers: {"Content-Type": "image/jpeg"},
        body: jpeg,
        signal,
      });
      if (response.redirected) throw new Error("Сессия истекла. Обновите страницу.");
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Не удалось прочитать номер.");
      if (result.number) {
        input.value = result.number;
        status.textContent = result.auto_open
          ? "Проверяем номер по следующему кадру…"
          : "Проверьте распознанный номер. Его можно исправить вручную.";
        if (result.auto_open && previous === result.number) {
          stop();
          form.requestSubmit();
          return;
        }
      }
      previous = result.auto_open ? result.number : "";
    }
    if (!signal.aborted) status.textContent = "Проверьте цифры или введите полный номер вручную.";
  }

  modal.addEventListener("shown.bs.modal", async () => {
    stop();
    input.value = "";
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
      status.textContent = "Камера доступна по HTTPS. Номер можно ввести вручную.";
      return;
    }
    session = new AbortController();
    const {signal} = session;
    status.textContent = "Открываем камеру…";
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: false, video: {facingMode: {ideal: "environment"}, width: {ideal: 1280}},
      });
      if (signal.aborted) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      video.srcObject = stream;
      await video.play();
      status.textContent = "Удерживайте обе группы цифр в рамках.";
      await read(signal);
    } catch (error) {
      if (!signal.aborted) status.textContent = error.message || "Введите номер вручную.";
    } finally {
      if (!signal.aborted) stop();
    }
  });
  modal.addEventListener("hide.bs.modal", stop);
  form.addEventListener("submit", stop);
  input.addEventListener("input", stop);
  window.addEventListener("pagehide", stop);
})();
