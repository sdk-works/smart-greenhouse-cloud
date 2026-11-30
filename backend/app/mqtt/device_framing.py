"""Bounded newline JSON stream assembly for serial DTUs only."""
import json
import time
from collections import OrderedDict

class DeviceJsonFrames:
    def __init__(self, max_bytes=16384, max_topics=256, ttl=5.0):
        self.buffers=OrderedDict();self.max_bytes=max_bytes;self.max_topics=max_topics;self.ttl=ttl
    def feed(self, topic, data, now=None):
        now=time.monotonic() if now is None else now
        for key in list(self.buffers):
            if now-self.buffers[key][1]>self.ttl:self.buffers.pop(key,None)
        old,_,discard=self.buffers.pop(topic,(b"",now,False))
        if discard:
            if b"\n" not in data:
                self.buffers[topic]=(b"",now,True);return []
            data=data.split(b"\n",1)[1]
        buf=old+data
        if len(buf)>self.max_bytes:
            # Never interpret a truncated suffix as a fresh accepted object.
            self.buffers[topic]=(b"",now,True)
            while len(self.buffers)>self.max_topics:self.buffers.popitem(last=False)
            return []
        out=[]
        while b"\n" in buf:
            line,buf=buf.split(b"\n",1)
            if not line.strip():continue
            try: obj=json.loads(line)
            except (ValueError,UnicodeError):continue
            if isinstance(obj,dict):out.append(obj)
        # MQTT senders may send complete JSON without a newline; accept those too.
        if buf.strip():
            try:obj=json.loads(buf)
            except (ValueError,UnicodeError):
                self.buffers[topic]=(buf,now,False)
                while len(self.buffers)>self.max_topics:self.buffers.popitem(last=False)
            else:
                if isinstance(obj,dict):out.append(obj)
        return out
