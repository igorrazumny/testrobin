"""REQ-594 clause 6, step 6 part 3, the disposable half: what each of the run's resources must look like, exactly
(deploy/aws/edge_fixture_run.py makes and removes them and judges what it finds by this file).

Every optional feature is named here in its inactive form, so that the complete comparison of config_compare.py finds
whatever is switched on beside the intent (A response headers policy, a continuous
deployment policy and a Lambda layer had passed as additions).
"""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("config_compare", Path(__file__).resolve().parent / "config_compare.py")
compare_ = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(compare_)
REGION = "us-east-2"
CACHING_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"           # CloudFront's managed policy "CachingDisabled", as the cutover uses
ALL_VIEWER_EXCEPT_HOST = "b689b0a8-53d0-40ab-baf2-68738e2966ac"     # the origin request policy the wake route uses
ORIGIN_ID, PAGE_PATH = "fixture", "/_wake/page"
# What CloudFront adds to a default-certificate distribution by itself, and the lists whose order is its own.
HARMLESS = {"config.ViewerCertificate.CertificateSource": ("cloudfront",), "config.ViewerCertificate.SSLSupportMethod": ("vip", "sni-only"),
            "config.ViewerCertificate.MinimumProtocolVersion": ("TLSv1", "TLSv1.2_2021")}
UNORDERED = ("config.DefaultCacheBehavior.AllowedMethods.Items", "config.DefaultCacheBehavior.AllowedMethods.CachedMethods.Items",
             "config.CacheBehaviors.Items[].AllowedMethods.Items", "config.CacheBehaviors.Items[].AllowedMethods.CachedMethods.Items")

TRUST = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}


def policy(n, acct):
    return {"Version": "2012-10-17", "Statement": [{"Sid": "OwnLog", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                                                     "Resource": f"arn:aws:logs:{REGION}:{acct}:log-group:{n['log']}:*"}]}


FUNCTION_SHAPE = {"Handler": "fixture.handler", "Runtime": "python3.13", "Timeout": 10, "MemorySize": 128, "Architectures": ["arm64"], "PackageType": "Zip"}




def function_wrong(got, run, digest, role):
    """Why a function's configuration is not exactly the one this run makes; empty when it is."""
    wrong = [k for k, v in FUNCTION_SHAPE.items() if got.get(k) != v]
    wrong += ["CodeSha256"] * (got.get("CodeSha256") != digest) + ["Role"] * (got.get("Role") != role)
    wrong += ["Environment"] * ((got.get("Environment") or {}).get("Variables") != {"FIXTURE_RUN": run})
    wrong += ["Layers"] * bool(got.get("Layers")) + ["VpcConfig"] * bool((got.get("VpcConfig") or {}).get("VpcId"))
    wrong += ["FileSystemConfigs"] * bool(got.get("FileSystemConfigs")) + ["KMSKeyArn"] * bool(got.get("KMSKeyArn"))
    wrong += ["DeadLetterConfig"] * bool((got.get("DeadLetterConfig") or {}).get("TargetArn"))
    wrong += ["TracingConfig"] * ((got.get("TracingConfig") or {}).get("Mode", "PassThrough") != "PassThrough")
    wrong += ["SnapStart"] * ((got.get("SnapStart") or {}).get("ApplyOn", "None") != "None")
    return wrong


def behaviour(**more):
    methods = {"Quantity": 2, "Items": ["HEAD", "GET"], "CachedMethods": {"Quantity": 2, "Items": ["HEAD", "GET"]}}
    return {"TargetOriginId": ORIGIN_ID, "ViewerProtocolPolicy": "redirect-to-https", "AllowedMethods": methods, "CachePolicyId": CACHING_DISABLED,
            "OriginRequestPolicyId": ALL_VIEWER_EXCEPT_HOST, "Compress": False, "SmoothStreaming": False, "FieldLevelEncryptionId": "",
            "LambdaFunctionAssociations": {"Quantity": 0}, "FunctionAssociations": {"Quantity": 0}, "GrpcConfig": {"Enabled": False},
            "TrustedKeyGroups": {"Enabled": False, "Quantity": 0}, "TrustedSigners": {"Enabled": False, "Quantity": 0}, **more}


def intended(n, host, oac, errors=()):
    """The distribution's whole configuration, every optional feature named in its inactive form. `errors` are the
    codes that get the custom error response (none in the unmapped phase)."""
    mapped = [{"ErrorCode": code, "ResponsePagePath": PAGE_PATH, "ResponseCode": "503", "ErrorCachingMinTTL": 0} for code in errors]
    return {"CallerReference": n["reference"], "Comment": n["comment"], "Enabled": True, "Aliases": {"Quantity": 0},
            "Origins": {"Quantity": 1, "Items": [{
                "Id": ORIGIN_ID, "DomainName": host, "OriginPath": "", "CustomHeaders": {"Quantity": 0},
                "CustomOriginConfig": {"HTTPPort": 80, "HTTPSPort": 443, "OriginProtocolPolicy": "https-only",
                                       "OriginSslProtocols": {"Quantity": 1, "Items": ["TLSv1.2"]}, "OriginReadTimeout": 30, "OriginKeepaliveTimeout": 5},
                "ConnectionAttempts": 3, "ConnectionTimeout": 10, "OriginShield": {"Enabled": False}, "OriginAccessControlId": oac}]},
            "OriginGroups": {"Quantity": 0}, "DefaultCacheBehavior": behaviour(),
            "CacheBehaviors": {"Quantity": 1, "Items": [behaviour(PathPattern=PAGE_PATH)]},
            "CustomErrorResponses": {"Quantity": len(mapped), **({"Items": mapped} if mapped else {})},
            "ViewerCertificate": {"CloudFrontDefaultCertificate": True},
            "Restrictions": {"GeoRestriction": {"RestrictionType": "none", "Quantity": 0}}, "WebACLId": "", "HttpVersion": "http2and3",
            "IsIPV6Enabled": True, "PriceClass": "PriceClass_All", "DefaultRootObject": "", "ContinuousDeploymentPolicyId": "", "Staging": False,
            "Logging": {"Enabled": False, "IncludeCookies": False, "Bucket": "", "Prefix": ""}}


def differs(wanted, config):
    return compare_.differences(config, wanted, HARMLESS, UNORDERED)


RIGHTS = {"cloudfront-url": ("lambda:InvokeFunctionUrl", "StringEquals", "lambda:FunctionUrlAuthType", "aws_iam", ("--function-url-auth-type", "AWS_IAM")),
          "cloudfront-invoke": ("lambda:InvokeFunction", "Bool", "lambda:InvokedViaFunctionUrl", "true", ("--invoked-via-function-url",))}


def right(statement, sid, function_arn, dist_arn):
    """Whether a statement of the function's policy is exactly the distribution's right `sid`, as Lambda writes it."""
    action, kind, key, value, _ = RIGHTS[sid]
    conditions = statement.get("Condition") or {}
    source = (conditions.get("ArnLike") or conditions.get("ArnEquals") or {}).get("AWS:SourceArn")
    return (statement.get("Effect") == "Allow" and statement.get("Principal") == {"Service": "cloudfront.amazonaws.com"}
            and statement.get("Action") == action and statement.get("Resource") == function_arn and source == dist_arn
            and str((conditions.get(kind) or {}).get(key)).lower() == value and set(conditions) == {kind, "ArnLike" if "ArnLike" in conditions else "ArnEquals"})
