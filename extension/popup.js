"use strict";
const button = document.getElementById("send");
const status = document.getElementById("status");
button.addEventListener("click", async () => {
  button.disabled = true;
  try {
    const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
    const url = new URL(tab.url || "");
    if (!["youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"].includes(url.hostname)) {
      throw new Error("Open a YouTube livestream tab first.");
    }
    const response = await fetch("http://localhost:8000/api/start", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({url: tab.url}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "The local app could not start recording.");
    status.textContent = "Stream sent. Check the local app for recording status.";
  } catch (error) {
    status.textContent = error instanceof TypeError ? "Start WhatDaClip at localhost:8000, then try again." : error.message;
  } finally {
    button.disabled = false;
  }
});
