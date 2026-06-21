const agentForm = document.getElementById("agent-form");
const agentInput = document.getElementById("agent-message");
const chatStream = document.getElementById("chat-stream");
const agentStatus = document.getElementById("agent-status");

function addMessage(role, text) {
  const article = document.createElement("article");
  article.className = `chat-message ${role === "operator" ? "operator-message" : "agent-message"}`;
  const label = document.createElement("span");
  label.textContent = role === "operator" ? "OPERATOR" : "NIGHT WATCH / CODEX";
  const copy = document.createElement("p");
  copy.textContent = text;
  article.append(label, copy);
  chatStream.append(article);
  chatStream.scrollTop = chatStream.scrollHeight;
  return article;
}

async function loadAgentStatus() {
  try {
    const status = await api("/api/agent/status");
    agentStatus.classList.toggle("online", status.authenticated);
    agentStatus.innerHTML = `<span></span> ${status.authenticated ? "CODEX OAUTH CONNECTED" : "CODEX SIGN-IN REQUIRED"}`;
  } catch (error) {
    agentStatus.innerHTML = "<span></span> CODEX UNAVAILABLE";
  }
}

agentForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = agentInput.value.trim();
  if (!message) return;
  addMessage("operator", message);
  agentInput.value = "";
  const pending = addMessage("agent", "Analyzing the redacted Night Watch snapshot...");
  agentForm.querySelector("button").disabled = true;
  try {
    const response = await api("/api/agent/chat", {
      method: "POST",
      body: JSON.stringify({message}),
    });
    pending.querySelector("p").textContent = response.response;
  } catch (error) {
    pending.querySelector("p").textContent = `Unable to complete request: ${error.message}`;
  } finally {
    agentForm.querySelector("button").disabled = false;
    agentInput.focus();
  }
});

document.querySelectorAll("[data-prompt]").forEach((button) => {
  button.addEventListener("click", () => {
    agentInput.value = button.dataset.prompt;
    agentInput.focus();
  });
});

loadAgentStatus();
