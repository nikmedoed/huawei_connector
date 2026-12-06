// Huawei Health 16.1.3.320: observe decoded records entering the weight UI.
// Requires Frida access to the running app; USB debugging alone is insufficient.
// No database keys, auth tokens, or TLS changes are captured here.
'use strict';

Java.perform(function () {
    const Data = Java.use('com.huawei.hihealth.HiHealthData');
    const Manager = Java.use('com.huawei.health.device.fatscale.multiusers.WeightDataManager');
    const method = Manager.getWeightBean.overload('com.huawei.hihealth.HiHealthData');

    function serializeValue(value) {
        if (value === null) return null;
        const name = value.getClass().getName().toString();
        const text = value.toString().toString();
        if (name === '[B') {
            const bytes = Java.array('byte', value);
            return { encoding: 'hex', value: bytes.map(b => (b & 255).toString(16).padStart(2, '0')).join('') };
        }
        if (name === 'java.lang.Boolean') return text === 'true';
        if (['java.lang.Double', 'java.lang.Float', 'java.lang.Integer',
            'java.lang.Long', 'java.lang.Short', 'java.lang.Byte'].includes(name)) {
            const number = Number(text);
            if (Number.isFinite(number) && (name !== 'java.lang.Long' || Number.isSafeInteger(number))) {
                return number;
            }
            return { javaType: name, value: text };
        }
        return text;
    }

    method.implementation = function (input) {
        // Call the original exactly once, retaining its return value and exceptions.
        const result = method.call(this, input);
        try {
            if (input !== null && result !== null) {
                const record = Java.cast(input, Data);
                const holder = record.getValueHolder();
                const iterator = holder.keySet().iterator();
                const values = {};
                while (iterator.hasNext()) {
                    const key = iterator.next().toString();
                    values[key] = serializeValue(holder.get(key));
                }
                send({
                    event: 'weight_record', schema: 1,
                    source: 'WeightDataManager.getWeightBean',
                    type: record.getType(), values: values
                });
            }
        } catch (error) {
            send({ event: 'capture_error', message: String(error) });
        }
        return result;
    };
    send({ event: 'hook_ready', target: 'WeightDataManager.getWeightBean' });
});
