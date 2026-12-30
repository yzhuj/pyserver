const encode = buffer => btoa(String.fromCharCode(...new Uint8Array(buffer)));
const dbName = 'pyserver-browser';

// Only the public key can be exported. IndexedDB stores the CryptoKey objects directly.
export async function identity(forget = false) {
  const open = indexedDB.open(dbName, 1);
  open.onupgradeneeded = () => open.result.createObjectStore('keys');
  const db = await new Promise((resolve, reject) => {
    open.onsuccess = () => resolve(open.result);
    open.onerror = () => reject(open.error);
  });
  try {
    const read = () => new Promise((resolve, reject) => {
      const query = db.transaction('keys').objectStore('keys').get('browser');
      query.onsuccess = () => resolve(query.result);
      query.onerror = () => reject(query.error);
    });
    if (!forget) {
      const saved = await read();
      if (saved) return saved;
    }
    const pair = forget ? null : await crypto.subtle.generateKey(
      {name:'ECDSA', namedCurve:'P-256'}, false, ['sign','verify']);
    await new Promise((resolve, reject) => {
      const tx = db.transaction('keys', 'readwrite');
      const store = tx.objectStore('keys');
      if (forget) store.clear();
      else {
        const query = store.get('browser');
        query.onsuccess = () => { if (!query.result) store.add(pair, 'browser'); };
      }
      tx.oncomplete = resolve;
      tx.onabort = () => reject(tx.error);
    });
    if (!forget) return await read();
  } finally {
    db.close();
  }
}

export function post(action, data) {
  return fetch('/auth/' + action, {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)
  });
}

export async function authenticate() {
  const pair = await identity();
  const key = encode(await crypto.subtle.exportKey('spki', pair.publicKey));
  const response = await post('challenge', {key});
  if (response.status === 403) return key;
  if (!response.ok) throw Error('Cannot request a challenge.');
  const {challenge} = await response.json();
  const signature = encode(await crypto.subtle.sign(
    {name:'ECDSA', hash:'SHA-256'}, pair.privateKey, new TextEncoder().encode(challenge)));
  if (!(await post('verify', {challenge, signature})).ok) throw Error('Sign-in failed.');
  return null;
}
