"""REQ-594 clause 6, step 6 part 3, the disposable half: what each of the run's resources must look like, exactly
(deploy/aws/edge_fixture_run.py makes and removes them and judges what it finds by this file).
"""
REGION = "us-east-2"
CACHING_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"           # CloudFront's managed policy "CachingDisabled", as the cutover uses
ALL_VIEWER_EXCEPT_HOST = "b689b0a8-53d0-40ab-baf2-68738e2966ac"     # the origin request policy the wake route uses
ORIGIN_ID, PAGE_PATH = "fixture", "/_wake/page"


def policy(n, acct):
    return {"Version": "2012-10-17", "Statement": [{"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                                                     "Resource": f"arn:aws:logs:{REGION}:{acct}:log-group:{n['log']}:*"}]}


def behaviour(**more):
    methods = {"Quantity": 2, "Items": ["HEAD", "GET"], "CachedMethods": {"Quantity": 2, "Items": ["HEAD", "GET"]}}
    return {"TargetOriginId": ORIGIN_ID, "ViewerProtocolPolicy": "redirect-to-https", "AllowedMethods": methods, "CachePolicyId": CACHING_DISABLED,
            "OriginRequestPolicyId": ALL_VIEWER_EXCEPT_HOST, "Compress": False, "SmoothStreaming": False, "FieldLevelEncryptionId": "",
            "LambdaFunctionAssociations": {"Quantity": 0}, "FunctionAssociations": {"Quantity": 0}, **more}


def intended(n, host, oac, errors=()):
    """The distribution's whole configuration. `errors` are the codes that get the custom error response (none in the
    unmapped phase)."""
    mapped = [{"ErrorCode": code, "ResponsePagePath": PAGE_PATH, "ResponseCode": "503", "ErrorCachingMinTTL": 0} for code in errors]
    return {"CallerReference": n["reference"], "Comment": n["comment"], "Enabled": True, "Aliases": {"Quantity": 0},
            "Origins": {"Quantity": 1, "Items": [{
                "Id": ORIGIN_ID, "DomainName": host, "OriginPath": "", "CustomHeaders": {"Quantity": 0},
                "CustomOriginConfig": {"HTTPPort": 80, "HTTPSPort": 443, "OriginProtocolPolicy": "https-only",
                                       "OriginSslProtocols": {"Quantity": 1, "Items": ["TLSv1.2"]}, "OriginReadTimeout": 30, "OriginKeepaliveTimeout": 5},
                "ConnectionAttempts": 3, "ConnectionTimeout": 10, "OriginShield": {"Enabled": False}, "OriginAccessControlId": oac}]},
            "DefaultCacheBehavior": behaviour(),
            "CacheBehaviors": {"Quantity": 1, "Items": [behaviour(PathPattern=PAGE_PATH)]},
            "CustomErrorResponses": {"Quantity": len(mapped), **({"Items": mapped} if mapped else {})},
            "ViewerCertificate": {"CloudFrontDefaultCertificate": True},
            "Restrictions": {"GeoRestriction": {"RestrictionType": "none", "Quantity": 0}}, "WebACLId": "", "HttpVersion": "http2and3",
            "IsIPV6Enabled": True, "PriceClass": "PriceClass_All", "DefaultRootObject": "",
            "Logging": {"Enabled": False, "IncludeCookies": False, "Bucket": "", "Prefix": ""}}


def differs(want, got, path="config"):
    """The paths at which `got` does not hold what `want` names. Lists are compared whole and in order, but for the two
    method lists, which CloudFront gives back in an order of its own. What `got` holds beyond `want` is not judged here."""
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return [path]
        return [p for key, value in want.items() for p in differs(value, got.get(key), f"{path}.{key}")]
    if isinstance(want, list) and isinstance(got, list) and path.endswith("Methods.Items"):
        return [] if sorted(want) == sorted(got) else [path]
    if isinstance(want, list) and isinstance(got, list) and len(want) == len(got):
        return [p for i, (w, g) in enumerate(zip(want, got)) for p in differs(w, g, f"{path}[{i}]")]
    return [] if want == got else [path]


RIGHTS = {"cloudfront-url": ("lambda:InvokeFunctionUrl", "StringEquals", "lambda:FunctionUrlAuthType", "aws_iam"),
          "cloudfront-invoke": ("lambda:InvokeFunction", "Bool", "lambda:InvokedViaFunctionUrl", "true")}


def right(statement, sid, function_arn, dist_arn):
    """Whether a statement of the function's policy is exactly the distribution's right `sid`, as Lambda writes it."""
    action, kind, key, value = RIGHTS[sid]
    conditions = statement.get("Condition") or {}
    source = (conditions.get("ArnLike") or conditions.get("ArnEquals") or {}).get("AWS:SourceArn")
    return (statement.get("Effect") == "Allow" and statement.get("Principal") == {"Service": "cloudfront.amazonaws.com"}
            and statement.get("Action") == action and statement.get("Resource") == function_arn and source == dist_arn
            and str((conditions.get(kind) or {}).get(key)).lower() == value and set(conditions) == {kind, "ArnLike" if "ArnLike" in conditions else "ArnEquals"})
