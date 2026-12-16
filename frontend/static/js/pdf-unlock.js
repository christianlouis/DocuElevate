// Leave the password in the input only until submission. Never store it in
// Alpine state, which can survive a failed request or a history navigation.
async function submitPdfPassword(input, ids, batch) {
  const body = JSON.stringify(batch ? { password: input.value, file_ids: ids } : { password: input.value });
  input.value = '';
  const path = batch ? 'unlock-batch' : ids[0] + '/unlock';
  const response = await fetch('/api/files/' + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body,
  });
  const data = await response.json();
  // A rate-limited batch can include successful files from the same call.
  if (!response.ok && !(batch && response.status === 429 && Array.isArray(data.unlocked))) {
    throw new Error(typeof data.detail === 'string' ? data.detail : input.dataset.error);
  }
  return data;
}
