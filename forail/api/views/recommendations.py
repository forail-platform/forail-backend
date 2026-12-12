from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from forail.api.generics import APIView
from forail.main.recommendations.engine import build_context, evaluate


class RecommendationsList(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        # The context counts the whole installation -- every organization's
        # projects by name, every tenant's quota, whether admin/admin still
        # works. That is for whoever runs the platform; for anyone else the
        # dashboard widget gets an empty list.
        user = request.user
        if not (user.is_superuser or getattr(user, 'is_system_auditor', False)):
            return Response({'count': 0, 'results': []})
        scope = request.query_params.get('scope', 'all')
        ctx = build_context()
        recs = evaluate(scope, ctx)
        return Response({'count': len(recs), 'results': [r.to_dict() for r in recs]})
