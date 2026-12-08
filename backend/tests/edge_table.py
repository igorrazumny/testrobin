"""REQ-594 step 6 part 5: a stand-in for the lifecycle table as the edge tool asks it through the aws command's
arguments: get-item, update-item, transact-write-items (Update, Put and ConditionCheck) and transact-get-items. It evaluates the condition grammar the tool uses
(attribute_not_exists, =, AND, OR, IN, parentheses) and SET with list_append, on typed values as DynamoDB keeps them,
and applies a transaction whole or not at all. A script of modes per write: ok, lost-applied (applied, the answer
lost), lost (not applied, the answer lost), late (not applied now, applied just before the next write), refused,
intervene (another writer's write lands first)."""
import json
import re

TOKEN = re.compile(r"\s*(attribute_not_exists|AND|OR|IN|[#:][A-Za-z0-9_]+|[(),=])")
ASSIGN = re.compile(r"(#\w+) = (?:list_append\((#\w+), (:\w+)\)|(:\w+))")


def said(code, operation, text="refused"):
    return 254, "", f"\naws: [ERROR]: An error occurred ({code}) when calling the {operation} operation: {text}\n"


def tokens(text):
    out, pos, text = [], 0, text.strip()
    while pos < len(text):
        found = TOKEN.match(text, pos)
        assert found, f"the stand-in cannot read the condition at {text[pos:]!r}"
        out.append(found.group(1))
        pos = found.end()
    return out


def holds(condition, item, names, values):
    """Whether `item` (typed values, or None when absent) meets the condition."""
    toks, i, item = tokens(condition), [0], item or {}

    def peek():
        return toks[i[0]] if i[0] < len(toks) else None

    def take(want=None):
        t = toks[i[0]]
        assert want is None or t == want, (t, want, condition)
        i[0] += 1
        return t

    def expr():
        value = term()
        while peek() == "OR":
            take()
            other = term()
            value = value or other
        return value

    def term():
        value = factor()
        while peek() == "AND":
            take()
            other = factor()
            value = value and other
        return value

    def factor():
        t = take()
        if t == "(":
            value = expr()
            take(")")
            return value
        if t == "attribute_not_exists":
            take("(")
            name = take()
            take(")")
            return names[name] not in item
        have, op = item.get(names[t]), take()
        if op == "=":
            return have is not None and have == values[take()]
        assert op == "IN", (op, condition)
        take("(")
        options = [values[take()]]
        while peek() == ",":
            take()
            options.append(values[take()])
        take(")")
        return have in options

    value = expr()
    assert i[0] == len(toks), condition
    return value


def applied(update, item, names, values):
    """The item after a SET of plain assignments and list_appends."""
    assert update.startswith("SET "), update
    new = dict(item or {})
    for name, base, more, value in ASSIGN.findall(update):
        new[names[name]] = {"L": (new.get(names[base]) or {"L": []})["L"] + values[more]["L"]} if base else values[value]
    return new


class Table:
    """The aws command for the lifecycle table: call it as aws_.aws(*args)."""

    def __init__(self):
        self.items, self.script, self.calls, self.pending, self.other = {}, [], [], None, None
        self.tx_script, self.transactions, self.tget_script = [], [], []
        self.dist, self.cf_script, self.cf_sent, self.cf_pending = None, [], [], None

    def transaction(self, args):
        """TransactWriteItems: every condition first, then all of it or nothing; the reasons by position."""
        tx = json.loads(open(self.arg(args, "--transact-items")[len("file://"):]).read())
        self.transactions.append(tx)
        mode = self.tx_script.pop(0) if self.tx_script else "ok"
        lost = (255, "", "\nRead timeout on endpoint URL: \"https://dynamodb.us-east-2.amazonaws.com/\"\n")
        if mode == "refused":
            return said("AccessDeniedException", "TransactWriteItems")
        if mode in ("intervene", "lost-intervene") and self.other:
            self.other(self)
        if mode in ("lost", "lost-intervene"):
            return lost

        def land():
            reasons = []
            for write in tx:
                (kind, body), = write.items()
                pk = (body["Item"] if kind == "Put" else body["Key"])["pk"]["S"]
                ok = holds(body["ConditionExpression"], self.items.get(pk), body.get("ExpressionAttributeNames", {}), body.get("ExpressionAttributeValues", {}))
                reasons.append("None" if ok else "ConditionalCheckFailed")
            if any(r != "None" for r in reasons):
                return reasons
            for write in tx:
                (kind, body), = write.items()
                if kind == "ConditionCheck":             # a condition only: it writes nothing (v .6, the sleep's fence)
                    continue
                if kind == "Put":
                    self.items[body["Item"]["pk"]["S"]] = body["Item"]
                    continue
                pk = body["Key"]["pk"]["S"]
                self.items[pk] = dict(applied(body["UpdateExpression"], self.items.get(pk), body["ExpressionAttributeNames"], body["ExpressionAttributeValues"]), pk={"S": pk})
            return None
        if mode == "late":
            self.pending = land
            return lost
        reasons = land()
        if reasons:
            return (254, "", "\naws: [ERROR]: An error occurred (TransactionCanceledException) when calling the TransactWriteItems operation: "
                             "Transaction cancelled, please refer cancellation reasons for specific reasons [" + ", ".join(reasons) + "]\n")
        return lost if mode == "lost-applied" else (0, "", "")

    def arg(self, args, name):
        return args[args.index(name) + 1]

    def __call__(self, *args):
        args = list(args)
        self.calls.append(args[:2])
        if self.pending and args[1] not in ("get-item", "transact-get-items"):   # a late write lands just before the next write, after the reads between
            self.pending()
            self.pending = None
        if args[:2] == ["dynamodb", "get-item"]:
            pk = json.loads(self.arg(args, "--key"))["pk"]["S"]
            item = self.items.get(pk)
            return 0, (json.dumps({"Item": item}) if item else ""), ""
        if args[:2] == ["dynamodb", "update-item"]:
            pk = json.loads(self.arg(args, "--key"))["pk"]["S"]
            names, values = json.loads(self.arg(args, "--expression-attribute-names")), json.loads(self.arg(args, "--expression-attribute-values"))
            condition, update = self.arg(args, "--condition-expression"), self.arg(args, "--update-expression")
            mode = self.script.pop(0) if self.script else "ok"
            if mode == "refused":
                return said("AccessDeniedException", "UpdateItem")
            if mode == "intervene" and self.other:
                self.other(self)
            if mode == "lost":
                return 255, "", "\nConnection was closed before we received a valid response from endpoint URL\n"

            def land():
                if holds(condition, self.items.get(pk), names, values):
                    self.items[pk] = dict(applied(update, self.items.get(pk), names, values), pk={"S": pk})
                    return True
                return False
            if mode == "late":
                self.pending = land
                return 255, "", "\nRead timeout on endpoint URL: \"https://dynamodb.us-east-2.amazonaws.com/\"\n"
            if not land():
                return said("ConditionalCheckFailedException", "UpdateItem", "The conditional request failed")
            if mode == "lost-applied":
                return 255, "", "\nRead timeout on endpoint URL: \"https://dynamodb.us-east-2.amazonaws.com/\"\n"
            return 0, "", ""
        if args[:2] == ["dynamodb", "transact-write-items"]:
            return self.transaction(args)
        if args[:2] == ["dynamodb", "transact-get-items"]:   # one atomic snapshot of the items asked, in order (v .6)
            mode = self.tget_script.pop(0) if self.tget_script else "ok"
            if mode == "fail":
                return 255, "", "\nRead timeout on endpoint URL: \"https://dynamodb.us-east-2.amazonaws.com/\"\n"
            gets = json.loads(self.arg(args, "--transact-items"))[:1 if mode == "short" else None]
            return 0, json.dumps({"Responses": [({"Item": self.items[g["Get"]["Key"]["pk"]["S"]]} if g["Get"]["Key"]["pk"]["S"] in self.items else {}) for g in gets]}), ""
        if args[:2] == ["cloudfront", "get-distribution"]:   # one distribution: an update goes InProgress, Deployed at the next read
            d = self.dist
            if self.cf_pending:                            # a late update shows from the next read on
                self.cf_pending()
                self.cf_pending = None
            answer = {"ETag": d["etag"], "Distribution": {"Id": d["id"], "Status": d["status"], "DistributionConfig": d["config"],
                                                          **{k: d[key] for k, key in (("ARN", "arn"), ("DomainName", "domain")) if key in d}}}
            d["status"] = "Deployed"
            return 0, json.dumps(answer), ""
        if args[:2] == ["cloudfront", "update-distribution"]:
            d, mode = self.dist, (self.cf_script.pop(0) if self.cf_script else "ok")
            etag, config = self.arg(args, "--if-match"), json.loads(open(self.arg(args, "--distribution-config")[len("file://"):]).read())
            self.cf_sent.append((etag, config))
            lost = (255, "", "\nConnection was closed before we received a valid response from endpoint URL\n")
            if mode == "refused":
                return said("AccessDenied", "UpdateDistribution")
            if mode == "lost":
                return lost
            if etag != d["etag"]:
                return said("PreconditionFailed", "UpdateDistribution")

            def land():
                d.update(config=config, etag=f"E{len(self.cf_sent)}NEW", status="InProgress")
            if mode == "late":
                self.cf_pending = land
                return lost
            land()
            return lost if mode == "lost-applied" else (0, json.dumps(d["etag"]), "")
        raise AssertionError(f"an AWS call the edge tool's tests do not expect: {args[:3]}")
