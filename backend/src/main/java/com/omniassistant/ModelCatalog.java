package com.omniassistant;

import com.baomidou.mybatisplus.annotation.TableId;
import com.baomidou.mybatisplus.annotation.TableName;
import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.fasterxml.jackson.annotation.JsonProperty;
import org.apache.ibatis.annotations.Mapper;

@Mapper
interface ModelCatalog extends BaseMapper<ModelCatalog.Model> {
    @TableName("model_configs")
    class Model {

        @TableId
        @JsonProperty("model_id")
        public String modelId;

        @JsonProperty("display_name")
        public String displayName;
    }
}
