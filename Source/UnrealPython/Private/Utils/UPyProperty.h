#pragma once

#include "Misc/EngineVersionComparison.h"
#include "Utils/UPyUtil.h"

namespace UPyUtil
{
	// UE 5.7 requires object flags. UE 5.8 deprecated that parameter.
	template <typename PropertyType>
	PropertyType* NewProperty(FFieldVariant Owner = {}, const FName& Name = DefaultPythonPropertyName)
	{
#if UE_VERSION_OLDER_THAN(5, 8, 0)
		return new PropertyType(Owner, Name, RF_NoFlags);
#else
		return new PropertyType(Owner, Name);
#endif
	}
}
