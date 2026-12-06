'use strict';

function inJava(action) {
    return new Promise((resolve, reject) => Java.perform(() => {
        try { resolve(action()); } catch (error) { reject(String(error)); }
    }));
}

rpc.exports = {
    catalog() {
        return inJava(() => {
            const context = Java.use('com.huawei.haf.application.BaseApplication').a();
            const manager = Java.use('com.huawei.hihealth.dictionary.HiHealthDictManager').e.overload('android.content.Context').call(
                Java.use('com.huawei.hihealth.dictionary.HiHealthDictManager'), context);
            const gson = Java.use('com.google.gson.Gson').$new();
            return JSON.parse(gson.toJson.overload('java.lang.Object').call(gson, manager.b()));
        });
    },
    authentication() {
        return inJava(() => {
            const Store = Java.use('com.huawei.thirdloginbasemodule.ThirdLoginDataStorageUtil');
            const manager = Java.use('com.huawei.login.huaweilogin.ThirdPartyLoginManager').getInstance();
            return {
                refresh_url: manager.getSyncUrl.overload('boolean').call(manager, true).toString()
                    + '/commonAbility/userAccessToken/refresh',
                refresh_token: Store.getRefreshTokenFromDb().toString(),
                access_expires_at: Store.getAccessTokenExpireTimeFromDb().toString(),
                refresh_expires_at: Store.getRefreshTokenExpireTimeFromDb().toString(),
                app_id: '10414141'
            };
        });
    },
    session(start, end, type) {
        return inJava(() => {
            const context = Java.use('com.huawei.haf.application.BaseApplication').a();
            const Factory = Java.use('com.huawei.hwcloudmodel.healthdatacloud.HealthDataCloudFactory');
            const Request = Java.use('com.huawei.hwcloudmodel.healthdatacloud.model.GetHealthDataByTimeReq');
            const Integer = Java.use('java.lang.Integer');
            const Long = Java.use('java.lang.Long');
            const gson = Java.use('com.google.gson.Gson').$new();
            const json = value => JSON.parse(gson.toJson.overload('java.lang.Object').call(gson, value));
            const request = Request.$new();
            request.setQueryType(Integer.valueOf(2));
            request.setDataType(Integer.valueOf(2));
            request.setType(Integer.valueOf(type));
            request.setStartTime(Long.valueOf(String(start)));
            request.setEndTime(Long.valueOf(String(end)));
            const factory = Factory.$new(context);
            return {url: request.getUrl().toString(), headers: json(factory.getHeaders()),
                body: json(factory.getBody(request))};
        });
    },
    tables() {
        return inJava(() => {
            const helper = Java.use('com.huawei.hihealthservice.db.helper.HiHealthDBHelper').e();
            const db = helper.getWritableDatabase();
            if (db === null) throw new Error('Database unavailable');
            const tables = [];
            const cursor = db.rawQuery("SELECT name FROM sqlite_master WHERE type='table'", null);
            try { while (cursor.moveToNext()) tables.push(cursor.getString(0).toString()); }
            finally { cursor.close(); }
            const counts = {};
            for (const table of tables) {
                if (!/^[A-Za-z0-9_]+$/.test(table)) continue;
                const c = db.rawQuery('SELECT COUNT(*) FROM "' + table + '"', null);
                try { c.moveToFirst(); counts[table] = Number(c.getLong(0)); }
                finally { c.close(); }
            }
            return {database: 'hihealth_003.db', counts: counts};
        });
    }
};
