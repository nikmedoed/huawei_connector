// Bound to Cut to 90. Accepts only the three observed Huawei sheets.
const TARGET_ID = '1cEqcd0jrzV_J58-HchL4fMsUlx6-0YxzfZfZp3dOYdI';
const TOKEN_SHA256 = '360b3467e79edaa892a335affd7536dedde1d9919a04db85ca6ad54a246b2426';
const SHEET_HEADERS = {
  'Вес': ['Дата','Замеров','Вес min','Вес max','Вес день','BIA','Жир %','Мышцы кг','Висц. жир','SMI','WHR','BMR','Вода %','Примечание'],
  'Активность': ['Дата','Шаги','Км','Active kcal','Тренировка мин','Тренировок','Самая длинная мин','Набор м','Нагрузка'],
  'Тренировки': ['Дата','Старт','Тип','Код','Мин','Км','Шаги','Active kcal','Avg HR','Max HR','Набор м','Спуск м','Метка']
};

function jsonReply(value) {
  return ContentService.createTextOutput(JSON.stringify(value)).setMimeType(ContentService.MimeType.JSON);
}

function doGet() {
  return jsonReply({ok:true, service:'Huawei Sheets receiver', schema:1});
}

function doPost(e) {
  const lock = LockService.getScriptLock();
  try {
    if (!e || !e.postData || e.postData.contents.length > 2000000) throw Error('Invalid request');
    const payload = JSON.parse(e.postData.contents);
    const bytes = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256,
      String(payload.token || ''), Utilities.Charset.UTF_8);
    const hash = bytes.map(b => ('0' + ((b + 256) % 256).toString(16)).slice(-2)).join('');
    if (hash !== TOKEN_SHA256) throw Error('Unauthorized');
    if (payload.schema !== 1 || !Number.isFinite(payload.timestamp) ||
        Math.abs(Date.now()/1000 - payload.timestamp) > 600) throw Error('Expired request');
    if (!payload.sheets || JSON.stringify(Object.keys(payload.sheets).sort()) !==
        JSON.stringify(Object.keys(SHEET_HEADERS).sort())) throw Error('Unexpected sheets');
    lock.waitLock(30000);
    const book = SpreadsheetApp.openById(TARGET_ID);
    const plans = [];
    const counts = {};
    const floorDay = 46301; // 2026-10-06; earlier history is preserved.
    const today = Math.floor((Date.now() + 4*3600000)/86400000) + 25569;
    for (const name of Object.keys(SHEET_HEADERS)) {
      const sheet = book.getSheetByName(name);
      const headers = SHEET_HEADERS[name];
      const spec = payload.sheets[name];
      if (!sheet || JSON.stringify(spec.headers) !== JSON.stringify(headers) ||
          JSON.stringify(sheet.getRange(1,1,1,headers.length).getValues()[0]) !==
          JSON.stringify(headers)) throw Error('Header mismatch');
      if (!Array.isArray(spec.rows) || spec.rows.length > 1000) throw Error('Too many rows');
      const width = headers.length;
      const last = Math.max(sheet.getLastRow(),1);
      const existing = last > 1 ? sheet.getRange(2,1,last-1,width).getValues() : [];
      const formulas = last > 1 ? sheet.getRange(2,1,last-1,width-1).getFormulas() : [];
      const index = new Map();
      const keyOf = r => name === 'Тренировки' ? String(r[1]) : dayValue(r[0]);
      existing.forEach((r,i) => {
        if (r[0] !== '') {
          const key = keyOf(r);
          if (index.has(key)) throw Error('Duplicate existing keys');
          index.set(key,i+2);
        }
      });
      const seen = new Set();
      let next = last + 1;
      counts[name] = {inserted:0, updated:0};
      for (const row of spec.rows) {
        if (!Array.isArray(row) || row.length !== width || !Number.isInteger(row[0]) ||
            row[0] < floorDay || row[0] >= today) throw Error('Invalid date or row width');
        if (row.some(v => v !== null && typeof v !== 'string' && typeof v !== 'number')) throw Error('Invalid cell');
        if (row.some(v => typeof v === 'number' && !Number.isFinite(v))) throw Error('Invalid number');
        if (row.some(v => typeof v === 'string' && (v.startsWith('=') || v.length>2000))) throw Error('Invalid text');
        if (name === 'Тренировки' && !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+04:00$/.test(row[1])) throw Error('Invalid start');
        const key = keyOf(row);
        if (seen.has(key)) throw Error('Duplicate incoming keys');
        seen.add(key);
        const oldRow = index.get(key);
        const target = oldRow || next++;
        if (oldRow && formulas[oldRow-2].some(Boolean)) throw Error('Formula in writable cells');
        const values = row.map(v => v === null ? '' : v);
        if (oldRow) {
          const previous = existing[oldRow-2];
          values.forEach((v,i) => { if (v === '' && previous[i] !== '') values[i] = previous[i]; });
          if (previous[width-1] !== '') values[width-1] = previous[width-1];
          counts[name].updated++;
        } else counts[name].inserted++;
        plans.push({sheet, target, values, exemplar:last, width, append:!oldRow});
      }
    }
    // All payload and workbook checks finish before the first write.
    for (const plan of plans) {
      if (plan.target > plan.sheet.getMaxRows()) plan.sheet.insertRowsAfter(plan.sheet.getMaxRows(),100);
      const range = plan.sheet.getRange(plan.target,1,1,plan.width);
      if (plan.append && plan.exemplar > 1) {
        plan.sheet.getRange(plan.exemplar,1,1,plan.width).copyTo(range, SpreadsheetApp.CopyPasteType.PASTE_FORMAT,false);
      }
      range.setValues([plan.values]);
      plan.sheet.getRange(plan.target,1).setNumberFormat('yyyy-mm-dd');
    }
    for (const name of Object.keys(counts)) {
      const sheet = book.getSheetByName(name);
      if (counts[name].inserted && sheet.getLastRow()>2) {
        sheet.getRange(2,1,sheet.getLastRow()-1,SHEET_HEADERS[name].length).sort(
          name === 'Тренировки' ? [{column:1,ascending:true},{column:2,ascending:true}] : {column:1,ascending:true});
      }
    }
    SpreadsheetApp.flush();
    return jsonReply({ok:true, counts});
  } catch (error) {
    // No tokens, request payloads, or personal records in responses/logs.
    return jsonReply({ok:false, error:String(error.message)});
  } finally {
    if (lock.hasLock()) lock.releaseLock();
  }
}

function dayValue(value) {
  if (value instanceof Date) {
    const parts = Utilities.formatDate(value,'Asia/Yerevan','yyyy-MM-dd').split('-').map(Number);
    return Math.round((Date.UTC(parts[0],parts[1]-1,parts[2])-Date.UTC(1899,11,30))/86400000);
  }
  return Number(value);
}
