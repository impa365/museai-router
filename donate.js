/* SPDX-License-Identifier: AGPL-3.0-or-later */
/* Copyright (C) 2026 Impa365 */
const code = document.getElementById('pixCode');
const button = document.getElementById('copyPix');

async function loadPix() {
  try {
    const response = await fetch('/donate/info', { credentials: 'same-origin' });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || 'erro');
    code.value = data.payload;
  } catch (error) {
    code.value = 'Não consegui carregar o código PIX: ' + error.message;
    button.disabled = true;
  }
}

button.addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText(code.value);
    button.textContent = 'Copiado!';
    setTimeout(() => { button.textContent = 'Copiar código PIX'; }, 2200);
  } catch (error) {
    code.focus();
    code.select();
    button.textContent = 'Selecione e copie';
  }
});

loadPix();
